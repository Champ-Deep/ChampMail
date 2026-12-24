"""Sign in to a customer's own SMTP and IMAP servers.

The hosts come from a customer, so they must be public (no scanning of our network) and must
speak TLS with a certificate for that name. The name is looked up once and we connect to the
address that was checked, so a second DNS answer cannot lead anywhere else.
"""
from __future__ import annotations

import asyncio
import imaplib
import ipaddress
import os
import socket
import ssl
import threading
from contextlib import contextmanager, suppress

import aiosmtplib

from app.config import get_settings
from app.services.mail_oauth import Token

OWN = "smtp"  # EmailAccount.platform of a mailbox its owner connected
TIMEOUT_S = 15  # for one step; TOTAL_S is for a whole conversation
TOTAL_S = 45
MAX_MAIL = 25_000_000
# IPv6 forms that carry an IPv4 address, which can be a private one.
CARRIERS = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "2002::/16")]


class HostRefused(OSError):
    """The name does not lead to a public address."""


class LoginFailed(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


def public_address(host: str, port: int) -> str:
    """Look the name up once and return an address that is safe to connect to."""
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise HostRefused("host was not found") from e
    found = sorted({row[4][0] for row in rows}, key=lambda a: ":" in a)
    for address in found if not get_settings().allow_private_mail_hosts else ():
        ip = ipaddress.ip_address(address.split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast or any(ip in net for net in CARRIERS):
            raise HostRefused("host is not on the public internet")
    return found[0]


class _NamedContext(ssl.SSLContext):
    """Default certificate checks for `name`, although the socket goes to an address."""
    name = ""

    def wrap_bio(self, incoming, outgoing, server_side=False, server_hostname=None, session=None):
        return super().wrap_bio(incoming, outgoing, server_side, self.name, session)


def _tls_context(host: str) -> ssl.SSLContext:
    context = _NamedContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    context.name = host
    return context


@contextmanager
def deadline(seconds: float):
    """Cuts the sockets given to the yielded function once the time is up. A socket timeout starts again
    with each byte, so a server that drips could otherwise hold a thread for hours."""
    handles, late = [], threading.Event()

    def cut():
        late.set()
        for handle in list(handles):
            with suppress(OSError):
                handle.shutdown(socket.SHUT_RDWR)

    def watch(sock):
        handles.append(socket.socket(fileno=os.dup(sock.fileno())))
        if late.is_set():
            cut()

    timer = threading.Timer(seconds, cut)
    timer.daemon = True
    timer.start()
    try:
        yield watch
    finally:
        timer.cancel()
        timer.join()
        for handle in handles:
            handle.close()


class _Pinned:
    def __init__(self, host, port, watch, **kw):
        self.address, self.watch = public_address(host, port), watch
        super().__init__(host, port, **kw)

    def dial(self, timeout):
        sock = socket.create_connection((self.address, self.port), timeout)
        self.watch(sock)
        return sock

    def read(self, size):
        if size > MAX_MAIL:  # the server says how much is coming: do not believe any number
            raise self.abort("answer too large")
        return super().read(size)


class _PlainImap(_Pinned, imaplib.IMAP4):
    def _create_socket(self, timeout):
        return self.dial(timeout)


class _TlsImap(_Pinned, imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        return self.ssl_context.wrap_socket(self.dial(timeout), server_hostname=self.host)


def open_imap(host: str, port: int, watch, timeout: float = TIMEOUT_S) -> imaplib.IMAP4:
    if port == 993:
        return _TlsImap(host, port, watch, ssl_context=ssl.create_default_context(), timeout=timeout)
    return _PlainImap(host, port, watch, timeout=timeout)  # local test servers only, see MailboxCreate


async def smtp_target(host: str, port: int) -> dict:
    """hostname and TLS arguments for aiosmtplib: the checked address, and the certificate of the name."""
    tls = smtp_tls(port)
    context = {"tls_context": _tls_context(host)} if any(tls.values()) else {}
    return {"hostname": await asyncio.to_thread(public_address, host, port), "port": port, **tls, **context}


def smtp_tls(port: int) -> dict:
    """TLS arguments for aiosmtplib. Plain text exists only for local test servers."""
    if get_settings().allow_private_mail_hosts and port not in (465, 587):
        return {"use_tls": False, "start_tls": False}
    return {"use_tls": port == 465, "start_tls": port != 465}


def why_refused(said: str | bytes) -> tuple[str, str]:
    """(code, sentence) for a refused SMTP sign-in. Microsoft says which of its two switches is off."""
    said = said.decode("utf-8", "replace") if isinstance(said, bytes) else str(said)
    if "SmtpClientAuthentication" in said:
        return "smtp_switched_off", ("Microsoft does not let this mailbox send from other programs yet. An administrator "
                                     "switches on Authenticated SMTP for it in the Microsoft 365 admin center")
    if "basic authentication" in said.lower():
        return "smtp_no_passwords", "Microsoft takes no passwords for this mailbox any more. Sign in with Microsoft instead"
    return "smtp_login_failed", "The SMTP server refused this username and password"


def imap_login(conn: imaplib.IMAP4, username: str, secret: str) -> None:
    if not isinstance(secret, Token):
        conn.login(username, secret)
        return
    # After a refusal the server first says why and waits for an empty line.
    answers = iter([f"user={username}\x01auth=Bearer {secret}\x01\x01".encode()])
    conn.authenticate("XOAUTH2", lambda _: next(answers, b""))


async def _smtp(host: str, port: int, username: str, password: str) -> None:
    client = None
    try:
        client = aiosmtplib.SMTP(timeout=TIMEOUT_S, **await smtp_target(host, port))
        async with asyncio.timeout(TOTAL_S):
            await client.connect()
            await (client.auth_xoauth2 if isinstance(password, Token) else client.login)(username, password)
    except HostRefused as e:
        raise LoginFailed("smtp_unreachable", f"The SMTP {e}") from e
    except aiosmtplib.SMTPAuthenticationError as e:
        code, detail = why_refused(e.message)
        if code == "smtp_login_failed" and isinstance(password, Token):
            detail = f"The account that signed in cannot send as {username}. Sign in with that address"
        raise LoginFailed(code, detail) from e
    except aiosmtplib.SMTPException as e:
        raise LoginFailed("smtp_unreachable", "The SMTP server could not be reached with a secure connection") from e
    except (OSError, asyncio.TimeoutError) as e:
        raise LoginFailed("smtp_unreachable", "The SMTP server could not be reached") from e
    finally:
        if client is not None:
            client.close()


def _imap(host: str, port: int, username: str, password: str) -> None:
    with deadline(TOTAL_S) as watch:
        _imap_login(host, port, username, password, watch)


def _imap_login(host: str, port: int, username: str, password: str, watch) -> None:
    try:
        conn = open_imap(host, port, watch)
    except HostRefused as e:
        raise LoginFailed("imap_unreachable", f"The IMAP {e}") from e
    except (OSError, imaplib.IMAP4.error) as e:
        raise LoginFailed("imap_unreachable", "The IMAP server could not be reached with a secure connection") from e
    try:
        imap_login(conn, username, password)
        if conn.select("INBOX", readonly=True)[0] != "OK":
            raise LoginFailed("imap_login_failed", "The IMAP server has no inbox for this mailbox")
    except imaplib.IMAP4.abort as e:
        raise LoginFailed("imap_unreachable", "The IMAP server closed the connection") from e
    except (imaplib.IMAP4.error, UnicodeError) as e:
        raise LoginFailed("imap_login_failed", f"The account that signed in cannot read {username}, or IMAP is switched off for it"
                          if isinstance(password, Token) else "The IMAP server refused this username and password") from e
    except OSError as e:
        raise LoginFailed("imap_unreachable", "The IMAP server stopped answering") from e
    finally:
        conn.shutdown()


async def sign_in(*, smtp: tuple[str, int], imap: tuple[str, int], username: str, password: str) -> None:
    """Raise LoginFailed unless both servers accept the credentials. Nothing is sent or changed.
    `password` is a password or a mail_oauth.Token."""
    await _smtp(*smtp, username, password)
    await asyncio.to_thread(_imap, *imap, username, password)
