"""POST /api/v1/mailboxes: an owner connects a mailbox they already have. Plus follow-up threading."""
import asyncio

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.crypto import decrypt_secret
from app.models import Domain, EmailAccount
from app.services import mail_login
from app.services import send as svc
from tests.test_send import HARBINGER, run

BODY = {"brand_id": "b1", "email": "Mira@Acme-Mail.com", "smtp_host": "smtp.acme-mail.com", "smtp_port": 587,
        "imap_host": "imap.acme-mail.com", "imap_port": 993, "username": "mira", "password": "s3cret-pw", "cap": 5}


@pytest.fixture
def logins(monkeypatch):
    """Records sign-ins; set logins.error to make the servers refuse."""
    class Logins(list):
        error = None

    seen = Logins()

    async def sign_in(**kw):
        seen.append(kw)
        if seen.error:
            raise seen.error
    monkeypatch.setattr(mail_login, "sign_in", sign_in)
    return seen


def scenario(client, fn):
    async def go(Session):
        async def inner(c):
            await fn(c, Session)
        await client(Session, inner)
    run(go)


def test_connect_stores_an_encrypted_login_and_can_send(client, logins, monkeypatch):
    async def check(c, Session):
        r = await c.post("/api/v1/mailboxes", json=BODY)
        assert r.status_code == 201, r.text
        box = r.json()
        assert (box["email"], box["domain"], box["status"], box["cap"]) == ("mira@acme-mail.com", "acme-mail.com", "active", 5)
        assert "s3cret-pw" not in r.text and logins[0]["password"] == "s3cret-pw"
        async with Session() as s:
            m = (await s.execute(select(EmailAccount))).scalar_one()
            d = (await s.execute(select(Domain))).scalar_one()
        assert "s3cret-pw" not in m.smtp_password_encrypted and decrypt_secret(m.smtp_password_encrypted) == "s3cret-pw"
        assert (d.brand_id, str(d.id), d.tracking_subdomain) == ("b1", box["domain_id"], "track.acme-mail.com")

        sent = []

        async def smtp(mailbox, msg):
            sent.append(msg)
        monkeypatch.setattr(svc, "submit_smtp", smtp)
        r = await c.post("/api/v1/send", json={**HARBINGER, "brand_id": "b1", "mailbox_id": box["id"], "in_reply_to": "first@acme-mail.com"})
        assert r.status_code == 200, r.text
        assert sent[0]["In-Reply-To"] == sent[0]["References"] == "<first@acme-mail.com>"
        assert sent[0]["From"].endswith("<mira@acme-mail.com>")
    scenario(client, check)


def test_a_refused_login_stores_nothing(client, logins):
    async def check(c, Session):
        logins.error = mail_login.LoginFailed("smtp_login_failed", "The SMTP server refused this username and password")
        r = await c.post("/api/v1/mailboxes", json=BODY)
        assert (r.status_code, r.json()["code"]) == (422, "smtp_login_failed")
        async with Session() as s:
            assert not (await s.execute(select(EmailAccount))).all() and not (await s.execute(select(Domain))).all()
    scenario(client, check)


def test_a_domain_belongs_to_one_brand(client, logins):
    async def check(c, Session):
        assert (await c.post("/api/v1/mailboxes", json=BODY)).status_code == 201
        r = await c.post("/api/v1/mailboxes", json={**BODY, "brand_id": "b2", "email": "eve@acme-mail.com"})
        assert (r.status_code, r.json()["code"]) == (409, "domain_taken") and len(logins) == 1
        second = await c.post("/api/v1/mailboxes", json={**BODY, "email": "ravi@acme-mail.com"})
        assert second.status_code == 201
        async with Session() as s:
            assert len((await s.execute(select(Domain))).all()) == 1
    scenario(client, check)


def test_connecting_again_gives_a_new_password_and_ends_a_login_pause(client, logins):
    async def check(c, Session):
        box = (await c.post("/api/v1/mailboxes", json=BODY)).json()
        for reason, after in (("imap_auth_failed: no", "active"), ("hold", "paused")):
            await c.patch(f"/api/v1/mailboxes/{box['id']}", json={"status": "paused", "reason": reason, "cap": 9})
            r = await c.post("/api/v1/mailboxes", json={**BODY, "password": "newer-pw"})
            assert (r.status_code, r.json()["id"], r.json()["status"], r.json()["cap"]) == (201, box["id"], after, 9)
        async with Session() as s:
            m = (await s.execute(select(EmailAccount))).scalar_one()
        assert decrypt_secret(m.imap_password_encrypted) == "newer-pw"
        await c.patch(f"/api/v1/mailboxes/{box['id']}", json={"status": "retired", "reason": "gone"})
        assert (await c.post("/api/v1/mailboxes", json=BODY)).status_code == 409
    scenario(client, check)


@pytest.mark.parametrize("change", [
    {"email": "a@gmail.com"}, {"email": "nope"}, {"email": "a@b"}, {"smtp_host": "127.0.0.1"}, {"smtp_host": "localhost"},
    {"smtp_port": 25}, {"smtp_port": 6379}, {"imap_port": 143}, {"cap": 0}, {"cap": 201}, {"password": ""}, {"brand_id": ""}])
def test_bad_input_never_reaches_a_mail_server(client, logins, change):
    async def check(c, Session):
        r = await c.post("/api/v1/mailboxes", json={**BODY, **change})
        assert r.status_code == 422 and not logins
    scenario(client, check)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "::ffff:192.168.0.4", "100.64.0.1", "0.0.0.0"])
def test_private_addresses_are_refused_at_login_and_at_send(monkeypatch, address):
    family = 10 if ":" in address else 2
    monkeypatch.setattr(mail_login.socket, "getaddrinfo", lambda *a, **k: [(family, 1, 6, "", (address, 587))])
    with pytest.raises(mail_login.LoginFailed) as e:
        asyncio.run(mail_login.sign_in(smtp=("mail.evil.com", 587), imap=("mail.evil.com", 993), username="u", password="p"))
    assert e.value.code == "smtp_unreachable"
    monkeypatch.setenv("EMAIL_ENCRYPTION_KEY", "test-encryption-key")
    from app.crypto import encrypt_secret
    box = EmailAccount(email="a@evil.com", platform="smtp", smtp_host="mail.evil.com", smtp_port=587,
                       smtp_password_encrypted=encrypt_secret("p"))
    with pytest.raises(svc.NotAttempted):
        asyncio.run(svc.submit_smtp(box, None))


def test_tls_is_required_unless_the_local_switch_is_on(monkeypatch):
    assert mail_login.smtp_tls(587) == {"use_tls": False, "start_tls": True}
    assert mail_login.smtp_tls(465) == {"use_tls": True, "start_tls": False}
    assert mail_login.smtp_tls(1025)["start_tls"] is True
    monkeypatch.setattr(get_settings(), "allow_private_mail_hosts", True)
    assert mail_login.smtp_tls(1025) == {"use_tls": False, "start_tls": False}


@pytest.mark.parametrize("value", ["<a@b.com>", "a b@c.com", "a@b.com\r\nBcc: x@y.com", "nope"])
def test_in_reply_to_must_be_a_message_id(client, value):
    async def check(c, Session):
        assert (await c.post("/api/v1/send", json={**HARBINGER, "in_reply_to": value})).status_code == 422
    scenario(client, check)


def test_provider_is_read_from_the_owners_smtp_host():
    from app.services.mx_checks import platform_of_host
    assert platform_of_host("smtp.gmail.com") == "google" and platform_of_host("smtp.office365.com") == "microsoft"
    assert platform_of_host("smtp.zoho.com") is None and platform_of_host("evilgmail.com") is None


def test_connect_against_real_mail_servers(client, monkeypatch):
    """TEST_OWN_SMTP and TEST_OWN_IMAP=host:port of one local mail server that knows box@own.example with password "box"."""
    import os
    smtp, imap = os.environ.get("TEST_OWN_SMTP"), os.environ.get("TEST_OWN_IMAP")
    if not (smtp and imap):
        pytest.skip("needs TEST_OWN_SMTP and TEST_OWN_IMAP")
    monkeypatch.setattr(get_settings(), "allow_private_mail_hosts", True)
    (sh, sp), (ih, ip) = smtp.rsplit(":", 1), imap.rsplit(":", 1)
    body = {"brand_id": "b1", "email": "box@own.example", "smtp_host": sh, "smtp_port": int(sp), "imap_host": ih,
            "imap_port": int(ip), "username": "box@own.example", "password": "box"}

    async def check(c, Session):
        bad = await c.post("/api/v1/mailboxes", json={**body, "password": "wrong"})
        assert (bad.status_code, bad.json()["code"]) == (422, "smtp_login_failed")
        down = await c.post("/api/v1/mailboxes", json={**body, "smtp_port": 1})
        assert (down.status_code, down.json()["code"]) == (422, "smtp_unreachable")
        r = await c.post("/api/v1/mailboxes", json=body)
        assert r.status_code == 201, r.text
        sent = await c.post("/api/v1/send", json={**HARBINGER, "brand_id": "b1", "to": "box@own.example"})
        assert sent.status_code == 200, sent.text
    scenario(client, check)
