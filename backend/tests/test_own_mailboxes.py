"""POST /api/v1/mailboxes: an owner connects a mailbox they already have. Plus follow-up threading."""
import asyncio

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.crypto import decrypt_secret
from app.models import Domain, EmailAccount
from app.services import domain_proof, mail_login
from app.services import send as svc
from tests.test_send import HARBINGER, run

BODY = {"brand_id": "b1", "email": "Mira@Acme-Mail.com", "smtp_host": "smtp.acme-mail.com", "smtp_port": 587,
        "imap_host": "imap.acme-mail.com", "imap_port": 993, "username": "mira", "password": "s3cret-pw", "cap": 5}


class Dns(dict):
    """TXT records by name. `prove` publishes what this brand was asked for; `down` is a resolver without an answer."""
    down = False

    def prove(self, domain, brand="b1"):
        want = domain_proof.record(brand, domain)
        self.setdefault(want["name"], []).append(want["value"])

    async def __call__(self, name, rtype):
        return None if self.down else self.get(name, [])


@pytest.fixture
def dns(monkeypatch):
    monkeypatch.setenv("EMAIL_ENCRYPTION_KEY", "test-encryption-key")
    zone = Dns()
    monkeypatch.setattr(domain_proof, "lookup", zone)
    return zone


@pytest.fixture
def logins(monkeypatch, dns):
    """Records sign-ins; set logins.error to make the servers refuse. acme-mail.com is proven for b1."""
    class Logins(list):
        error = None

    seen = Logins()
    dns.prove("acme-mail.com")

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
    {"email": "a@gmail.com"}, {"email": "a@yahoo.co.in"}, {"email": "a@outlook.in"}, {"email": "nope"}, {"email": "a@b"}, {"smtp_host": "127.0.0.1"}, {"smtp_host": "localhost"},
    {"smtp_port": 25}, {"smtp_port": 6379}, {"imap_port": 143}, {"cap": 0}, {"cap": 201}, {"password": ""}, {"brand_id": ""}])
def test_bad_input_never_reaches_a_mail_server(client, logins, change):
    async def check(c, Session):
        r = await c.post("/api/v1/mailboxes", json={**BODY, **change})
        assert r.status_code == 422 and not logins
    scenario(client, check)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "::ffff:192.168.0.4", "100.64.0.1", "0.0.0.0",
                                     "64:ff9b::7f00:1", "2002:a00:1::"])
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


def test_a_login_alone_does_not_give_anyone_a_domain(client, logins, dns):
    """The caller names the servers, so its own server can accept any login for any address."""
    async def check(c, Session):
        theft = {**BODY, "email": "ceo@victim-corp.com", "smtp_host": "smtp.evil.com", "imap_host": "imap.evil.com"}
        r = await c.post("/api/v1/mailboxes", json=theft)
        assert (r.status_code, r.json()["code"]) == (422, "domain_unproven") and not logins
        asked = r.json()["record"]
        assert asked["name"] == "_champmail.victim-corp.com" and asked["value"].startswith("champmail-verify=")
        async with Session() as s:
            assert not (await s.execute(select(Domain))).all()
        dns.prove("victim-corp.com", "b2")  # the owner's record says nothing about the thief
        assert (await c.post("/api/v1/mailboxes", json=theft)).json()["code"] == "domain_unproven"
        assert (await c.post("/api/v1/mailboxes", json={**theft, "brand_id": "b2"})).status_code == 201
        dns.down = True
        other = await c.post("/api/v1/mailboxes", json={**theft, "email": "a@slow-dns.com"})
        assert (other.status_code, other.json()["code"]) == (503, "dns_unavailable")
        again = await c.post("/api/v1/mailboxes", json={**theft, "brand_id": "b2", "password": "newer"})
        assert again.status_code == 201  # a domain already held needs no second proof
    scenario(client, check)


def test_an_operator_frees_a_domain_for_its_owner(client, logins, dns):
    async def check(c, Session):
        old = (await c.post("/api/v1/mailboxes", json=BODY)).json()
        dns.prove("acme-mail.com", "b2")
        theirs = {**BODY, "brand_id": "b2"}
        assert (await c.post("/api/v1/mailboxes", json=theirs)).json()["code"] == "domain_taken"
        path = f"/api/v1/domains/{old['domain_id']}/release"
        assert (await c.post(path, json={})).status_code == 422
        r = await c.post(path, json={"reason": "wrong brand"})
        assert r.status_code == 200, r.text
        assert (await c.post(path, json={"reason": "again"})).status_code == 409
        async with Session() as s:
            m = await s.get(EmailAccount, __import__("uuid").UUID(old["id"]))
            assert m.status == "retired" and not m.smtp_password_encrypted and not m.imap_password_encrypted
        new = await c.post("/api/v1/mailboxes", json=theirs)
        assert new.status_code == 201 and new.json()["id"] != old["id"] and new.json()["status"] == "active"
    scenario(client, check)


def test_the_connection_goes_to_the_checked_address_with_the_names_certificate(monkeypatch, tmp_path):
    """DNS that changes its answer after the check gets no second question, and a wrong name is still refused."""
    import datetime as dt
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "good.test")])
    today = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(today - dt.timedelta(days=1)).not_valid_after(today + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("good.test")]), False)
            .add_extension(x509.BasicConstraints(True, None), True).sign(key, hashes.SHA256()))
    pem = tmp_path / "pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    asked = []

    def address(host, port):
        asked.append(host)
        return "127.0.0.1"
    monkeypatch.setattr(mail_login, "public_address", address)
    monkeypatch.setattr(mail_login._NamedContext, "load_default_certs", lambda self: self.load_verify_locations(pem))

    async def go(host):
        async def serve(r, w):
            w.write(b"220 hi\r\n")
            while line := await r.readline():
                w.write(b"250-hi\r\n250 AUTH PLAIN\r\n" if line[:4] == b"EHLO" else b"235 ok\r\n")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem)
        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=ctx)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(mail_login, "smtp_tls", lambda p: {"use_tls": True, "start_tls": False})
        try:
            await mail_login._smtp(host, port, "u", "p")
        finally:
            server.close()
    asyncio.run(go("good.test"))
    assert asked == ["good.test"]
    with pytest.raises(mail_login.LoginFailed):
        asyncio.run(go("other.test"))


def test_a_server_that_drips_cannot_hold_a_login(monkeypatch):
    import socket
    import threading
    import time
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = listener.accept()
        with conn:
            for _ in range(200):
                try:
                    conn.sendall(b"*")
                except OSError:
                    return
                time.sleep(0.05)
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(mail_login, "TOTAL_S", 0.5)
    monkeypatch.setattr(get_settings(), "allow_private_mail_hosts", True)
    began = time.monotonic()
    with listener, pytest.raises(mail_login.LoginFailed) as e:
        mail_login._imap("127.0.0.1", listener.getsockname()[1], "u", "p")
    assert e.value.code == "imap_unreachable" and time.monotonic() - began < 2


def test_what_became_of_a_send(client, logins, monkeypatch):
    from datetime import datetime, timedelta
    from app.models import SendDispatch

    async def check(c, Session):
        box = (await c.post("/api/v1/mailboxes", json=BODY)).json()

        async def smtp(mailbox, msg):
            pass
        monkeypatch.setattr(svc, "submit_smtp", smtp)

        async def ask():
            return (await c.get("/api/v1/send/outcome", params={"key": "k 1:0"})).json()
        assert await ask() == {"state": "none"}
        sent = await c.post("/api/v1/send", json={**HARBINGER, "mailbox_id": box["id"], "brand_id": "b1", "idempotency_key": "k 1:0"})
        assert sent.status_code == 200, sent.text
        assert await ask() == {"state": "sent", "message_id": sent.json()["message_id"], "response": sent.json()}
        for age, state in ((1, "sending"), (30, "unknown")):
            async with Session() as s:
                row = (await s.execute(select(SendDispatch))).scalar_one()
                row.status, row.updated_at = "sending", datetime.utcnow() - timedelta(minutes=age)
                await s.commit()
            assert (await ask())["state"] == state
        assert (await c.get("/api/v1/send/outcome", params={"key": "x"}, headers={"X-API-Key": "no"})).status_code == 401
    scenario(client, check)
