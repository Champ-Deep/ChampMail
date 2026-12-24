"""poll_all against real Postgres with a scripted IMAP client: isolation, timeout bound, auth-failure pause.

The real-server version of this lives in test_gate5_imap.py.
"""
import imaplib
import time
import os
import uuid

import pytest
from sqlalchemy import select, text

from app.crypto import encrypt_secret
from app.models import EmailAccount, Domain
from app.services import bounce_poller as bp
from app.services import send as svc
from tests.helpers import add_dispatch, outbox
from tests.test_outbound_events_bounces import dsn
from tests.test_send import run, seed

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


class FakeImap:
    """Hosts: bad.test refuses the login, busy.test hangs up on it, down.test is unreachable, anything else serves one unseen DSN."""
    opened: list = []
    timeouts: list = []

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host = host
        FakeImap.opened.append(host)
        FakeImap.timeouts.append(timeout)
        if host == "down.test":
            raise ConnectionRefusedError("down")

    def login(self, user, password):
        if self.host == "bad.test":
            raise imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")
        if self.host == "busy.test":
            raise imaplib.IMAP4.abort("socket error: EOF")

    def shutdown(self):
        pass

    def select(self, mailbox):
        pass

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"7"]
        if cmd == "FETCH":
            return "OK", [(b"7 (BODY[])", dsn("5.1.1", orig_id=f"<{self.host}-1@champmail.test>"))]
        return "OK", [b""]

    def logout(self):
        pass


@pytest.fixture(autouse=True)
def fake_imap(monkeypatch):
    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeImap)
    FakeImap.opened, FakeImap.timeouts = [], []


async def add_box(Session, dom, name, host, **kw):
    async with Session() as s:
        b = EmailAccount(id=uuid.uuid4(), name=name, email=f"{name}@x.test", domain_id=dom, imap_host=host,
                         imap_password_encrypted=encrypt_secret("pw"), smtp_host="smtp.test",
                         smtp_password_encrypted=encrypt_secret("pw"), **kw)
        s.add(b)
        await s.commit()
        return b.id


async def poll(Session):
    async with Session() as s:
        return await bp.poll_all(s)


async def box(Session, id):
    async with Session() as s:
        return (await s.execute(select(EmailAccount).where(EmailAccount.id == id))).scalar_one()


async def world(Session, hosts):
    """A domain whose mailboxes polled in order `hosts`, each with a dispatch for the DSN its host serves."""
    dom, (_,) = await seed(Session)  # its mailbox has no IMAP settings, so it is never polled
    ids = {}
    for i, h in enumerate(hosts):
        ids[h] = await add_box(Session, dom, f"b{i}", h)
        await add_dispatch(Session, dom, ids[h], message_id=f"{h}-1@champmail.test")
    return dom, ids


def test_broken_first_mailbox_does_not_stop_the_second_and_is_paused_only_on_auth_failure():
    async def go(Session):
        dom, ids = await world(Session, ["bad.test", "busy.test", "down.test", "good.test"])
        total = await poll(Session)
        return total, {h: await box(Session, i) for h, i in ids.items()}, await outbox(Session)
    total, boxes, rows = run(go)
    assert set(FakeImap.opened) == {"bad.test", "busy.test", "down.test", "good.test"}  # read side by side
    assert total == 1 and [(r.event_type, r.message_id) for r in rows] == [("bounced", "good.test-1@champmail.test")]
    bad = boxes["bad.test"]
    assert bad.status == "paused" and bad.status_reason.startswith("imap_auth_failed: ")
    assert "AUTHENTICATIONFAILED" in bad.status_reason
    # a server that is away or hangs up is NOT an auth failure; healthy box untouched
    for host in ("down.test", "busy.test"):
        assert (boxes[host].status, boxes[host].status_reason) == ("active", None)
    assert (boxes["good.test"].status, boxes["good.test"].status_reason) == ("active", None)


def test_a_login_that_cannot_be_stored_does_not_break_the_next_mailbox(monkeypatch):
    async def go(Session):
        _, ids = await world(Session, ["one.test", "good.test"])
        first = (await box(Session, ids["one.test"])).imap_password_encrypted
        async with Session() as s:
            await s.execute(text("ALTER TABLE email_accounts ADD CHECK (imap_password_encrypted <> 'refused')"))
            await s.commit()

        async def unlock(stored):
            return "pw", "refused" if stored == first else None
        monkeypatch.setattr(bp.mail_oauth, "unlock", unlock)
        return await poll(Session), await outbox(Session)
    total, rows = run(go)
    assert total == 1 and [r.message_id for r in rows] == ["good.test-1@champmail.test"]


def test_imap_connection_uses_a_timeout():
    async def go(Session):
        await world(Session, ["good.test"])
        await poll(Session)
    run(go)
    assert FakeImap.timeouts and set(FakeImap.timeouts) == {bp.IMAP_TIMEOUT_S}


def test_auth_failure_pauses_the_mailboxs_sending_only():
    async def go(Session):
        dom, ids = await world(Session, ["bad.test", "good.test"])
        await poll(Session)
        async with Session() as s:
            with pytest.raises(svc.SendRefused) as e:
                await svc.claim_mailbox(s, mailbox_id=ids["bad.test"])
        async with Session() as s:
            ok = await svc.claim_mailbox(s, mailbox_id=ids["good.test"])  # sibling on the same domain still sends
        async with Session() as s:
            d = (await s.execute(select(Domain).where(Domain.id == dom))).scalar_one()
        return (e.value.status, e.value.code), ok.mailbox.id == ids["good.test"], (d.paused, d.status, d.send_status)
    assert run(go) == ((409, "mailbox_paused"), True, (False, "verified", "active"))


@pytest.mark.parametrize("status,reason", [("paused", "operator: investigating"), ("retired", "decommissioned")])
def test_manual_pause_or_retire_is_never_overwritten_by_an_auth_failure(status, reason):
    async def go(Session):
        dom, _ = await world(Session, [])
        id = await add_box(Session, dom, "m", "bad.test", status=status, status_reason=reason)
        await poll(Session)
        await poll(Session)
        return await box(Session, id)
    b = run(go)
    assert (b.status, b.status_reason) == (status, reason)


def test_auth_paused_mailbox_is_left_alone_until_an_operator_resumes_it():
    async def go(Session):
        dom, ids = await world(Session, ["bad.test"])
        await poll(Session)
        n1 = FakeImap.opened.count("bad.test")
        await poll(Session)
        n2 = FakeImap.opened.count("bad.test")  # not retried while paused by auth failure
        paused = await box(Session, ids["bad.test"])
        # operator PATCH /mailboxes/{id} {status: active, reason: ...}: polled again, and the worker never resumed it itself
        async with Session() as s:
            m = await s.get(EmailAccount, ids["bad.test"])
            m.status, m.status_reason = "active", "credentials rotated"
            await s.commit()
        await poll(Session)
        return n1, n2, paused.status, FakeImap.opened.count("bad.test"), (await box(Session, ids["bad.test"])).status
    n1, n2, status, n3, after = run(go)
    assert (n1, n2, status) == (1, 1, "paused")
    assert n3 == 2 and after == "paused"  # fails again with the same bad credentials, paused again with a fresh reason


def test_a_manually_paused_mailbox_is_still_polled_so_its_bounces_are_not_lost():
    async def go(Session):
        dom, _ = await world(Session, [])
        id = await add_box(Session, dom, "m", "good.test", status="paused", status_reason="operator")
        await add_dispatch(Session, dom, id, message_id="good.test-1@champmail.test")
        return await poll(Session), await outbox(Session), (await box(Session, id)).status
    total, rows, status = run(go)
    assert total == 1 and len(rows) == 1 and status == "paused"


class BigImap(FakeImap):
    """Its server sends far more than it is asked for."""
    asked = []

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b" ".join(b"%d" % i for i in range(1, 201))]
        if cmd == "FETCH":
            BigImap.asked.append(args[1])
            return "OK", [(b"x", dsn("5.1.1", orig_id=f"<{self.host}-1@champmail.test>") + b"x" * 3_000_000)]
        return "OK", [b""]


def test_one_mailbox_cannot_fill_the_memory(monkeypatch):
    monkeypatch.setattr(imaplib, "IMAP4_SSL", BigImap)
    BigImap.asked = []
    mb = bp.Mailbox("id", "a@x.test", "good.test", 993, True, "u", "pw", "INBOX")
    seen = bp._fetch_dsns(mb)
    assert set(BigImap.asked) == {f"(BODY.PEEK[]<0.{bp.MAX_DSN}>)"}
    assert sum(len(raw) for _, raw in seen) < bp.MAX_VISIT + bp.MAX_DSN and len(seen) < 200
    assert bp.parse_dsn(seen[0][1]).message_id == "good.test-1@champmail.test"  # the start is enough


def test_only_a_few_mailboxes_are_held_at_a_time(monkeypatch):
    held, most = set(), []
    fetch, mark = bp._fetch_dsns, bp._mark_seen
    monkeypatch.setattr(bp, "_fetch_dsns", lambda acc: (held.add(acc.id), most.append(len(held)), fetch(acc))[2])
    monkeypatch.setattr(bp, "_mark_seen", lambda acc, uids: (mark(acc, uids), held.discard(acc.id))[0])

    async def go(Session):
        await world(Session, [f"g{i}.test" for i in range(20)])
        return await poll(Session)
    assert run(go) == 20 and max(most) <= bp.PARALLEL


def _status_only(**fields):
    lines = "\n".join(f"{k.replace('_', '-')}: {v}" for k, v in fields.items())
    return dsn("5.1.1", orig_id="<odd-1@champmail.test>").replace(b"Diagnostic-Code: ", lines.encode() + b"\nX: ", 1)


def _returned(orig_id):  # the whole email comes back, not only its headers
    return dsn("5.1.1", orig_id=orig_id).replace(b"text/rfc822-headers", b"message/rfc822")


ODD = {
    "empty id": _returned("<>"),
    "literal id": _returned("<[1234]@x.test>"),
    "nul": _status_only(Diagnostic_Code="smtp; a\x00b"),
    "long recipient": dsn("5.1.1").replace(b"bob@example.com", b"b" * 3000 + b"@example.com"),
    "not a report": b'Content-Type: multipart/report; boundary="b"\n\n--b\nContent-Type: message/delivery-status\n\n--b--\n',
    "half a character": _status_only(Diagnostic_Code="smtp; x").replace(b"smtp; x", b"smtp; \xed\xa0\x80"),
}


class OddImap(FakeImap):
    odd, seen = b"", []

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"1 2"]
        if cmd == "FETCH":
            return "OK", [(b"x", self.odd if args[0] == b"1" else dsn("5.1.1", orig_id="<good.test-1@champmail.test>"))]
        OddImap.seen.append(args[0])
        return "OK", [b""]


def odd_then_good(monkeypatch, raw):
    monkeypatch.setattr(imaplib, "IMAP4_SSL", OddImap)
    OddImap.odd, OddImap.seen = raw, []

    async def go(Session):
        await world(Session, ["good.test"])
        await poll(Session)
        return [r.message_id for r in await outbox(Session)]
    assert run(go) == ["good.test-1@champmail.test"]
    assert OddImap.seen == [b"1", b"2"]


@pytest.mark.parametrize("raw", ODD.values(), ids=ODD)
def test_an_odd_report_does_not_stop_the_good_one_behind_it(monkeypatch, raw):
    odd_then_good(monkeypatch, raw)


def test_a_report_that_cannot_be_read_at_all_is_skipped(monkeypatch, caplog):
    real = bp.parse_dsn

    def parse(raw):
        if raw == b"broken":
            raise RecursionError
        return real(raw)
    monkeypatch.setattr(bp, "parse_dsn", parse)
    odd_then_good(monkeypatch, b"broken")
    assert "could not be read" in caplog.text


@pytest.mark.parametrize("raw", [
    b"From: " + b'"a" ' * 60_000 + b"\n" + dsn("5.1.1"),
    dsn("5.1.1", orig_id="<" + "a." * 120_000 + "@x>"),
    b"Content-Type: multipart/report; " + b"a=b; " * 50_000 + b"\n\nhi",
])
def test_no_report_keeps_the_reader_busy(raw):
    started = time.monotonic()
    bp.parse_dsn(raw)
    assert time.monotonic() - started < 2
