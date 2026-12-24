"""Sign in to a customer's own SMTP and IMAP servers.

The hosts come from a customer, so they must be public (no scanning of our network) and must
speak TLS with a certificate for that name. The address is checked right before each connection.
A host that changes its DNS answer in between still has to present that certificate.
"""
from __future__ import annotations

import asyncio
import imaplib
import ipaddress
import socket
import ssl

import aiosmtplib

from app.config import get_settings

OWN = "smtp"  # EmailAccount.platform of a mailbox its owner connected
TIMEOUT_S = 15


class HostRefused(OSError):
    """The name does not lead to a public address."""


class LoginFailed(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


def check_public(host: str, port: int) -> None:
    if get_settings().allow_private_mail_hosts:
        return
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise HostRefused("host not found") from e
    for row in rows:
        ip = ipaddress.ip_address(row[4][0].split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise HostRefused("host is not on the public internet")


def smtp_tls(port: int) -> dict:
    """TLS arguments for aiosmtplib. Plain text exists only for local test servers."""
    if get_settings().allow_private_mail_hosts and port not in (465, 587):
        return {"use_tls": False, "start_tls": False}
    return {"use_tls": port == 465, "start_tls": port != 465}


async def _smtp(host: str, port: int, username: str, password: str) -> None:
    client = aiosmtplib.SMTP(hostname=host, port=port, timeout=TIMEOUT_S, **smtp_tls(port))
    try:
        await asyncio.to_thread(check_public, host, port)
        await client.connect()
        await client.login(username, password)
    except HostRefused as e:
        raise LoginFailed("smtp_unreachable", f"The SMTP {e}") from e
    except aiosmtplib.SMTPAuthenticationError as e:
        raise LoginFailed("smtp_login_failed", "The SMTP server refused this username and password") from e
    except aiosmtplib.SMTPException as e:
        raise LoginFailed("smtp_unreachable", "The SMTP server could not be reached with a secure connection") from e
    except (OSError, asyncio.TimeoutError) as e:
        raise LoginFailed("smtp_unreachable", "The SMTP server could not be reached") from e
    finally:
        client.close()


def _imap(host: str, port: int, username: str, password: str) -> None:
    try:
        check_public(host, port)
        if port == 993:
            conn = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S)
        else:  # local test servers only, see MailboxCreate
            conn = imaplib.IMAP4(host, port, timeout=TIMEOUT_S)
    except HostRefused as e:
        raise LoginFailed("imap_unreachable", f"The IMAP {e}") from e
    except (OSError, imaplib.IMAP4.error) as e:
        raise LoginFailed("imap_unreachable", "The IMAP server could not be reached with a secure connection") from e
    try:
        conn.login(username, password)
        if conn.select("INBOX", readonly=True)[0] != "OK":
            raise LoginFailed("imap_login_failed", "The IMAP server has no inbox for this mailbox")
    except imaplib.IMAP4.abort as e:
        raise LoginFailed("imap_unreachable", "The IMAP server closed the connection") from e
    except (imaplib.IMAP4.error, UnicodeError) as e:
        raise LoginFailed("imap_login_failed", "The IMAP server refused this username and password") from e
    except OSError as e:
        raise LoginFailed("imap_unreachable", "The IMAP server stopped answering") from e
    finally:
        conn.shutdown()


async def sign_in(*, smtp: tuple[str, int], imap: tuple[str, int], username: str, password: str) -> None:
    """Raise LoginFailed unless both servers accept the credentials. Nothing is sent or changed."""
    await _smtp(*smtp, username, password)
    await asyncio.to_thread(_imap, *imap, username, password)
