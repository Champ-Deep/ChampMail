"""Sign in with Microsoft or Google, against small servers that speak the real SMTP, IMAP and token protocols."""
import asyncio
import base64
import dataclasses
import json
import time
from email.message import EmailMessage
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.crypto import decrypt_secret, encrypt_secret
from app.models import EmailAccount
from app.services import bounce_poller, mail_login, mail_oauth
from app.services import send as svc
from tests.test_own_mailboxes import dns, scenario  # noqa: F401  (a fixture)

WANTED = {"brand_id": "b1", "email": "mira@acme-mail.com", "provider": "microsoft", "cap": 5,
          "redirect_uri": "https://app.example.com/app/mailboxes"}


class World:
    """One provider: its token page, its SMTP and its IMAP server. Each accepts only the newest access token."""

    def __init__(self):
        self.asked, self.sent, self.servers, self.issued = [], [], [], 0
        self.refresh, self.error, self.owner, self.smtp_off = "refresh-0", None, "mira@acme-mail.com", False

    def good(self, encoded: bytes) -> bool:
        return base64.b64decode(encoded) == f"user={self.owner}\x01auth=Bearer access-{self.issued}\x01\x01".encode()

    async def token_page(self, r, w):
        head = (await r.readuntil(b"\r\n\r\n")).decode().lower()
        size = int(head.split("content-length: ")[1].split("\r\n")[0])
        form = {k: v[0] for k, v in parse_qs((await r.readexactly(size)).decode()).items()}
        self.asked.append(form)
        ok = not self.error and (form["grant_type"] == "authorization_code" or form["refresh_token"] == self.refresh)
        if ok:
            self.issued += 1
            self.refresh = f"refresh-{self.issued}"
            body = {"access_token": f"access-{self.issued}", "expires_in": 3600, "refresh_token": self.refresh}
        else:
            body = {"error": self.error or "invalid_grant", "error_description": "AADSTS: Mira of tenant X"}
        raw = json.dumps(body).encode()
        w.write(b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % (
            200 if ok else 400, len(raw)) + raw)
        await w.drain()
        w.close()

    async def smtp(self, r, w):
        w.write(b"220 hi\r\n")
        while line := await r.readline():
            word = line.split()[0].upper() if line.split() else b""
            if word == b"EHLO":
                w.write(b"250-hi\r\n250 AUTH XOAUTH2\r\n")
            elif word == b"AUTH":
                if self.smtp_off:
                    w.write(b"535 5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled for the Mailbox.\r\n")
                elif self.good(line.split()[2]):
                    w.write(b"235 ok\r\n")
                else:
                    w.write(b"334 eyJzdGF0dXMiOiI0MDAifQ==\r\n")
                    await r.readline()
                    w.write(b"535 5.7.3 Authentication unsuccessful\r\n")
            elif word == b"DATA":
                w.write(b"354 go\r\n")
                self.sent.append(await r.readuntil(b"\r\n.\r\n"))
                w.write(b"250 ok\r\n")
            else:
                w.write(b"250 ok\r\n")

    async def imap(self, r, w):
        w.write(b"* OK hi\r\n")
        while line := await r.readline():
            tag, word = line.split()[0], line.split()[1].upper()
            if word == b"AUTHENTICATE":
                w.write(b"+ \r\n")
                if not self.good(await r.readline()):
                    w.write(b"+ eyJzdGF0dXMiOiI0MDAifQ==\r\n")
                    assert await r.readline() == b"\r\n"
                    w.write(tag + b" NO AUTHENTICATE failed.\r\n")
                    continue
            elif word == b"CAPABILITY":
                w.write(b"* CAPABILITY IMAP4REV1 AUTH=XOAUTH2\r\n")
            elif word == b"UID":
                w.write(b"* SEARCH\r\n")
            elif word == b"LOGOUT":
                w.write(b"* BYE\r\n")
            w.write(tag + b" OK done\r\n")

    async def open(self, monkeypatch):
        ports = []
        for handler in (self.token_page, self.smtp, self.imap):
            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            self.servers.append(server)
            ports.append(server.sockets[0].getsockname()[1])
        monkeypatch.setitem(mail_oauth.PROVIDERS, "microsoft", dataclasses.replace(
            mail_oauth.PROVIDERS["microsoft"], token=f"http://127.0.0.1:{ports[0]}/token",
            smtp=("127.0.0.1", ports[1]), imap=("127.0.0.1", ports[2])))


@pytest.fixture
def world(monkeypatch, dns):  # noqa: F811
    settings = get_settings()
    monkeypatch.setattr(settings, "allow_private_mail_hosts", True)
    monkeypatch.setattr(settings, "microsoft_client_id", "app-id")
    monkeypatch.setattr(settings, "microsoft_client_secret", "app-secret")
    monkeypatch.setattr(mail_oauth, "_held", {})
    return World()


async def come_back(c, **changed):
    """Start, sign in there, and return with a code: the answer of the last step."""
    r = await c.post("/api/v1/mailboxes/sign-in", json=WANTED)
    assert r.status_code == 200, r.text
    asked = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["url"]).query).items()}
    return asked, await c.post("/api/v1/mailboxes/sign-in/finish", json={
        "brand_id": "b1", "ticket": r.json()["ticket"], "state": asked["state"], "code": "the-code", **changed})


async def the_box(Session):
    async with Session() as s:
        return (await s.execute(select(EmailAccount))).scalar_one()


def test_the_whole_way_connect_send_read_and_renew(client, world, monkeypatch):
    async def check(c, Session):
        await world.open(monkeypatch)
        assert (await c.get("/api/v1/mailboxes/sign-in")).json() == {"providers": ["microsoft"]}
        asked, r = await come_back(c)
        assert (asked["client_id"], asked["login_hint"], asked["code_challenge_method"]) == ("app-id", WANTED["email"], "S256")
        assert "app-secret" not in str(asked) and "SMTP.Send" in asked["scope"] and "offline_access" in asked["scope"]
        assert r.status_code == 201 and r.json()["email"] == WANTED["email"], r.text
        first = world.asked[0]
        assert (first["code"], first["client_secret"], first["redirect_uri"]) == ("the-code", "app-secret", WANTED["redirect_uri"])
        challenge = base64.urlsafe_b64encode(__import__("hashlib").sha256(first["code_verifier"].encode()).digest())
        assert challenge.rstrip(b"=").decode() == asked["code_challenge"]
        box = await the_box(Session)
        assert decrypt_secret(box.imap_password_encrypted) == {"provider": "microsoft", "refresh_token": "refresh-1"}
        assert "refresh-1" not in box.imap_password_encrypted + r.text

        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = WANTED["email"], "a@b.example", "Hi"
        msg.set_content("Hello")
        await svc.submit_smtp(box, msg)
        assert len(world.sent) == 1 and len(world.asked) == 1, "the token of the sign-in is still good, so none is asked for"

        mail_oauth._held.clear()  # an hour later
        async with Session() as s:
            assert await bounce_poller.poll_all(s) == 0
        box = await the_box(Session)
        assert world.asked[1]["grant_type"] == "refresh_token" and box.status == "active"
        for stored in (box.imap_password_encrypted, box.smtp_password_encrypted):
            assert decrypt_secret(stored)["refresh_token"] == "refresh-2", "the new one is kept, or it ends after 90 days"
        await svc.submit_smtp(box, msg)
        assert len(world.sent) == 2 and len(world.asked) == 2
    scenario(client, check)


def test_only_an_ended_sign_in_pauses_a_mailbox_and_a_new_one_ends_the_pause(client, world, monkeypatch):
    async def check(c, Session):
        await world.open(monkeypatch)
        assert (await come_back(c))[1].status_code == 201

        async def poll():
            mail_oauth._held.clear()
            async with Session() as s:
                await bounce_poller.poll_all(s)
            return await the_box(Session)
        world.error = "invalid_client"  # our own secret ran out: that must not stop every mailbox at once
        box = await poll()
        assert box.status == "active"
        with pytest.raises(svc.NotAttempted):
            await svc.submit_smtp(box, EmailMessage())
        world.error = "invalid_grant"
        box = await poll()
        assert box.status == "paused" and box.status_reason.startswith("imap_auth_failed: Microsoft ended the sign-in")
        assert "Mira" not in box.status_reason
        with pytest.raises(svc.NotAttempted):
            await svc.submit_smtp(box, EmailMessage())
        world.error = None
        assert (await come_back(c))[1].status_code == 201
        assert (await the_box(Session)).status == "active"
    scenario(client, check)


def test_the_brand_can_read_its_mailbox_with_a_token_but_never_gets_a_password(client, world, monkeypatch):
    async def check(c, Session):
        await world.open(monkeypatch)
        made = (await come_back(c))[1].json()
        assert made["sign_in"] == "microsoft"
        url = f"/api/v1/mailboxes/{made['id']}/imap-login"
        r = await c.post(url, json={"brand_id": "b1"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert (r.json()["username"], r.json()["access_token"]) == (WANTED["email"], "access-1")
        assert "refresh" not in r.text
        assert (await c.post(url, json={"brand_id": "b2"})).status_code == 404
        assert (await c.post(url, json={"brand_id": "b1"}, headers={"X-API-Key": "wrong"})).status_code == 401
        mail_oauth._held.clear()
        world.error = "invalid_client"
        assert (await c.post(url, json={"brand_id": "b1"})).status_code == 503
        world.error = "invalid_grant"
        r = await c.post(url, json={"brand_id": "b1"})
        assert r.status_code == 409 and r.json()["code"] == "sign_in_ended"
        async with Session() as s:
            await s.execute(update(EmailAccount).values(imap_password_encrypted=encrypt_secret("a-password")))
            await s.commit()
        r = await c.post(url, json={"brand_id": "b1"})
        assert r.status_code == 422 and "a-password" not in r.text
        assert (await c.get("/api/v1/mailboxes")).json()[0]["sign_in"] is None
    scenario(client, check)


def test_a_new_sign_in_is_not_overwritten_by_the_renewal_of_the_old_one(client, world, monkeypatch):
    async def check(c, Session):
        await world.open(monkeypatch)
        assert (await come_back(c))[1].status_code == 201
        mail_oauth._held.clear()
        newer, unlock = encrypt_secret({"provider": "microsoft", "refresh_token": "newer"}), mail_oauth.unlock

        async def slow(stored):
            answer = await unlock(stored)
            async with Session() as s:
                await s.execute(update(EmailAccount).values(imap_password_encrypted=newer, smtp_password_encrypted=newer))
                await s.commit()
            return answer
        monkeypatch.setattr(mail_oauth, "unlock", slow)
        async with Session() as s:
            await bounce_poller.poll_all(s)
        assert (await the_box(Session)).imap_password_encrypted == newer

        def refused(*_):
            raise bounce_poller.ImapAuthError("refused")
        monkeypatch.setattr(bounce_poller, "_fetch_dsns", refused)
        # What the server says of the old login does not count against the newer one.
        for wait, world.refresh, status in ((slow, "newer", "active"), (unlock, "newest", "paused")):
            monkeypatch.setattr(mail_oauth, "unlock", wait)
            mail_oauth._held.clear()
            newer = encrypt_secret({"provider": "microsoft", "refresh_token": "newest"})
            async with Session() as s:
                await bounce_poller.poll_all(s)
            assert (await the_box(Session)).status == status
    scenario(client, check)


@pytest.mark.parametrize("changed, code", [
    ({"state": "of somebody else"}, "sign_in_expired"), ({"state": "ä"}, "sign_in_expired"),
    ({"ticket": "gAAAAAnonsense"}, "sign_in_expired"), ({"brand_id": "b2"}, "sign_in_expired")])
def test_a_return_that_was_not_started_here_asks_nobody_for_a_token(client, world, monkeypatch, changed, code):
    async def check(c, Session):
        await world.open(monkeypatch)
        _, r = await come_back(c, **changed)
        assert (r.status_code, r.json()["code"], world.asked) == (422, code, [])
        stored = encrypt_secret({"provider": "microsoft", "refresh_token": "x"})
        assert (await come_back(c, ticket=stored))[1].json()["code"] == "sign_in_expired"
        now = time.time()
        monkeypatch.setattr(mail_oauth.time, "time", lambda: now - 16 * 60)
        r = await c.post("/api/v1/mailboxes/sign-in", json=WANTED)
        monkeypatch.setattr(mail_oauth.time, "time", lambda: now)
        state = parse_qs(urlsplit(r.json()["url"]).query)["state"][0]
        late = await c.post("/api/v1/mailboxes/sign-in/finish", json={"brand_id": "b1", "ticket": r.json()["ticket"], "state": state, "code": "c"})
        assert "15 minutes" in late.json()["detail"] and world.asked == []
    scenario(client, check)


def test_what_the_servers_refuse_is_said_so_that_a_person_can_fix_it(client, world, monkeypatch):
    async def check(c, Session):
        await world.open(monkeypatch)
        world.owner = "someone-else@acme-mail.com"
        r = (await come_back(c))[1]
        assert (r.status_code, r.json()["code"]) == (422, "smtp_login_failed") and "Sign in with that address" in r.json()["detail"]
        world.owner, world.smtp_off = WANTED["email"], True
        r = (await come_back(c))[1]
        assert r.json()["code"] == "smtp_switched_off" and "Authenticated SMTP" in r.json()["detail"]
        world.smtp_off, world.error = False, "invalid_grant"
        r = (await come_back(c))[1]
        assert r.json()["code"] == "sign_in_expired" and "Mira" not in r.text
        async with Session() as s:
            assert not (await s.execute(select(EmailAccount))).all()
    scenario(client, check)
    assert mail_login.why_refused(b"5.7.139 Authentication unsuccessful, basic authentication is disabled.")[0] == "smtp_no_passwords"


def test_it_is_offered_only_when_set_up_and_a_free_address_or_another_return_page_is_refused(client, dns):  # noqa: F811
    async def check(c, Session):
        assert (await c.get("/api/v1/mailboxes/sign-in")).json() == {"providers": []}
        r = await c.post("/api/v1/mailboxes/sign-in", json=WANTED)
        assert (r.status_code, r.json()["code"]) == (422, "sign_in_unavailable")
        settings = get_settings()
        settings.google_client_id = settings.google_client_secret = "x"
        try:
            for change, code in ({"email": "a@gmail.com"}, "public_domain"), ({}, "domain_unproven"):
                r = await c.post("/api/v1/mailboxes/sign-in", json={**WANTED, "provider": "google", **change})
                assert (r.status_code, r.json()["code"]) == (422, code)
            r = await c.post("/api/v1/mailboxes/sign-in", json={**WANTED, "redirect_uri": "http://evil.example/x"})
            assert r.status_code == 422
        finally:
            settings.google_client_id = settings.google_client_secret = ""
    scenario(client, check)
