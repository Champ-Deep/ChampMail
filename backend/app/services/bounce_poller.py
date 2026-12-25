"""IMAP DSN poller: classify hard (5.x.x) vs soft (4.x.x), store both, emit `bounced` for hard only.

A 2.x.x DSN with Action: delivered is a real delivery receipt and emits `delivered` (never stored as
a bounce). An IMAP authentication failure pauses that one mailbox's sending (spec 3.12); the worker
never sets a mailbox back to active, and skips polling the mailboxes it paused until an operator
PATCHes them active.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import email
from email.policy import EmailPolicy
import hashlib
import imaplib
import logging
import re
import ssl

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import InterfaceError, OperationalError

from app.models.bounce import Bounce
from app.models.email_account import EmailAccount
from app.models.send_dispatch import SendDispatch
from app.services import mail_login, mail_oauth
from app.services.outbound_events import UnknownDispatch, emit

log = logging.getLogger("champmail.bounces")

_STATUS = re.compile(r"([245])\.\d{1,3}\.\d{1,3}")
# Server-side filter so non-DSN mail is never downloaded or marked read.
_SEARCH = '(UNSEEN HEADER Content-Type "report-type=delivery-status")'
IMAP_TIMEOUT_S = 20  # socket timeout per IMAP operation: a hung server cannot stall the whole poll
POLL_TOTAL_S = 60  # for one whole visit: a server that drips cannot hold it open
MAX_DSNS = 200  # per visit; the rest stays unseen for the next one
MAX_DSN = 256_000  # bytes read of one report: what it says comes first, the returned email after it
MAX_VISIT = 5_000_000  # bytes kept from one mailbox, whatever its server says; the rest waits as well
PARALLEL = 8  # mailboxes held at the same time, so a slow server does not hold up the others
IMAP_AUTH_REASON = "imap_auth_failed"


@dataclass
class Dsn:
    status: str
    kind: str  # hard | soft | delivered
    message_id: str | None
    recipient: str | None
    diagnostic: str | None


class _Careful(EmailPolicy):
    """Limits each header: the time Python's reader takes grows with the square of its length."""

    def header_source_parse(self, sourcelines):
        name, value = super().header_source_parse(sourcelines)
        return name, value[:4000]


def _field(part, name: str) -> str:
    """One header as text PostgreSQL can hold. Python's reader raises on some, such as Message-ID: <>."""
    try:
        value = str(part.get(name) or "")
    except Exception:
        value = next((str(v) for k, v in part.raw_items() if k.lower() == name.lower()), "")
    return " ".join(value.replace("\x00", "").encode("utf-8", "replace").decode().split())


def _bare(mid: str) -> str | None:
    # services/send.py returns (and clients store) the id without angle brackets.
    return mid.strip("<> ")[:998] or None


def parse_dsn(raw: bytes) -> Dsn | None:
    """Parse an RFC 3464 DSN. Returns None for anything that is not a failed/delayed DSN."""
    msg = email.message_from_bytes(raw, policy=_Careful())
    status = recipient = diagnostic = message_id = action = None
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/delivery-status" and status is None:
            for block in part.get_payload():  # first block is per-message, the rest per-recipient
                m = _STATUS.match(_field(block, "Status"))
                if m:
                    status = m.group(0)
                    recipient = _field(block, "Final-Recipient").split(";")[-1].strip()[:255] or None
                    diagnostic = _field(block, "Diagnostic-Code") or None
                    action = _field(block, "Action").lower()
                    break
        elif ctype == "message/rfc822" and message_id is None:
            message_id = _bare(_field(part.get_payload()[0], "Message-ID"))
        elif ctype == "text/rfc822-headers" and message_id is None:
            message_id = _bare(_field(email.message_from_string(part.get_payload(), policy=_Careful()), "Message-ID"))
    if status is None:
        return None
    if status[0] == "2":  # a receipt, never a bounce; only Action: delivered says the recipient's server took it
        return Dsn(status, "delivered", message_id, recipient, diagnostic) if action == "delivered" else None
    return Dsn(status, "hard" if status[0] == "5" else "soft", message_id, recipient, diagnostic)


@dataclass(frozen=True)
class Mailbox:
    """Plain copy of the IMAP fields: ORM rows expire on rollback and can't be read after it."""
    id: object
    email: str
    host: str
    port: int
    ssl: bool
    username: str
    login: str  # encrypted
    folder: str
    own: bool = False  # connected by its owner, so the host is checked before each connection
    secret: str = field(default="", repr=False)  # the password or access token, for this visit


def _snapshot(acc: EmailAccount) -> Mailbox:
    ssl = bool(acc.imap_use_ssl)
    return Mailbox(acc.id, acc.email, acc.imap_host, acc.imap_port or (993 if ssl else 143), ssl,
                   acc.imap_username or acc.email, acc.imap_password_encrypted,
                   acc.imap_mailbox or "INBOX", acc.platform == mail_login.OWN)


class ImapAuthError(Exception):
    """The server refused this mailbox's credentials (as opposed to being unreachable or slow)."""


def _connect(mb: Mailbox, watch) -> imaplib.IMAP4:
    if mb.own:
        conn = mail_login.open_imap(mb.host, mb.port, watch, timeout=IMAP_TIMEOUT_S)
    elif mb.ssl:  # imaplib checks no certificate unless it is given a context that does
        conn = imaplib.IMAP4_SSL(mb.host, mb.port, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT_S)
    else:
        conn = imaplib.IMAP4(mb.host, mb.port, timeout=IMAP_TIMEOUT_S)
    try:
        mail_login.imap_login(conn, mb.username, mb.secret)
    except imaplib.IMAP4.abort:  # the server hung up, which says nothing about the login
        raise
    except imaplib.IMAP4.error as e:  # a NO or BAD reply to the login; other network faults are OSError
        conn.shutdown()
        raise ImapAuthError(str(e)) from e
    conn.select(mb.folder)
    return conn


def _fetch_dsns(acc: Mailbox) -> list[tuple[bytes, bytes]]:
    """Return (uid, raw message) for each unseen DSN. BODY.PEEK leaves them unseen until stored."""
    with mail_login.deadline(POLL_TOTAL_S) as watch:
        conn = _connect(acc, watch)
        try:
            _, data = conn.uid("SEARCH", None, _SEARCH)
            out, size = [], 0
            for uid in data[0].split()[:MAX_DSNS]:
                _, msgs = conn.uid("FETCH", uid, f"(BODY.PEEK[]<0.{MAX_DSN}>)")
                raw = msgs[0][1][:MAX_DSN]  # a server can answer with more than it was asked for
                size += len(raw)
                out.append((uid, raw))
                if size >= MAX_VISIT:
                    break
            return out
        finally:
            conn.logout()


def _mark_seen(acc: Mailbox, uids: list[bytes]) -> None:
    with mail_login.deadline(POLL_TOTAL_S) as watch:
        conn = _connect(acc, watch)
        try:
            for uid in uids:
                conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
        finally:
            conn.logout()


async def process_dsn(session, account_id, raw: bytes) -> str | None:
    """Store one DSN and queue its event in ONE transaction. Safe to run twice on the same DSN."""
    dsn = parse_dsn(raw)
    if dsn is None:
        return None
    if dsn.kind != "delivered":
        # ON CONFLICT instead of catching IntegrityError: a rollback would expire the
        # caller's EmailAccount and break the async lazy-load that follows.
        await session.execute(pg_insert(Bounce).values(
            email_account_id=account_id, dsn_hash=hashlib.sha256(raw).hexdigest(),
            message_id=dsn.message_id, recipient=dsn.recipient, status_code=dsn.status,
            kind=dsn.kind, diagnostic=dsn.diagnostic,
        ).on_conflict_do_nothing(index_elements=["dsn_hash"]))
    event = {"hard": "bounced", "delivered": "delivered"}.get(dsn.kind)
    # Whoever runs this mailbox can put any mail in it, and every recipient knows a Message-ID.
    # So a report counts only in the mailbox that sent the message.
    if event and dsn.message_id and (await session.execute(select(SendDispatch.id).where(
            SendDispatch.message_id == dsn.message_id, SendDispatch.mailbox_id != account_id))).first():
        log.warning("%s DSN %s quotes Message-ID %s of another mailbox, not emitted", dsn.kind, dsn.status, dsn.message_id)
    elif event and dsn.message_id:
        try:
            await emit(session, event, dsn.message_id)
        except UnknownDispatch:  # a DSN is not proof we sent it: no event for a message we never dispatched
            log.warning("%s DSN %s for %s quotes unknown Message-ID %s, not emitted", dsn.kind, dsn.status, dsn.recipient, dsn.message_id)
    elif event:
        log.warning("%s DSN %s for %s has no original Message-ID, not emitted", dsn.kind, dsn.status, dsn.recipient)
    await session.commit()
    return dsn.kind


async def _process_or_skip(session, acc: Mailbox, uid: bytes, raw: bytes) -> None:
    """Anyone can send a report. An odd one is logged and marked seen, never in the way of the next."""
    try:
        await process_dsn(session, acc.id, raw)
    except (OperationalError, InterfaceError):  # the database is away: every report waits for the next visit
        raise
    except Exception as e:
        await session.rollback()
        log.error("bounce report %s in %s could not be read and was skipped: %s", uid, acc.email, type(e).__name__)


async def _pause_for_auth_failure(session, acc: Mailbox, err: Exception) -> None:
    """Pause only this mailbox's sending. WHERE status='active' so a manual pause/retire keeps its own reason,
    and WHERE the login is still the refused one, since the owner may have connected again meanwhile."""
    await session.rollback()
    res = await session.execute(
        update(EmailAccount).where(EmailAccount.id == acc.id, EmailAccount.status == "active",
                                   EmailAccount.imap_password_encrypted == acc.login)
        .values(status="paused", status_reason=f"{IMAP_AUTH_REASON}: {err}"[:500])
    )
    await session.commit()
    log.error("IMAP authentication failed for %s: %s", acc.email, "sending paused" if res.rowcount else "already not active or signed in again, left as is")


async def _unlock(session, store: asyncio.Lock, acc: Mailbox) -> Mailbox:
    """Fill in the password or access token for one visit, and keep the new refresh token if there is one."""
    try:
        secret, renewed = await mail_oauth.unlock(acc.login)
    except mail_oauth.SignInEnded as e:
        raise ImapAuthError(str(e)) from e
    if renewed:
        async with store:  # only over the login it came from: the owner may have connected again meanwhile
            try:
                await session.execute(
                    update(EmailAccount)
                    .where(EmailAccount.id == acc.id, EmailAccount.imap_password_encrypted == acc.login)
                    .values(smtp_password_encrypted=renewed, imap_password_encrypted=renewed))
                await session.commit()
            except Exception:  # the other visits share this session
                await session.rollback()
                raise
    return replace(acc, secret=secret, login=renewed or acc.login)


async def poll_all(session) -> int:
    accounts = (await session.execute(
        select(EmailAccount).where(
            EmailAccount.is_active.is_(True),
            EmailAccount.imap_host.is_not(None),
            EmailAccount.imap_password_encrypted.is_not(None),
            # Paused by an earlier auth failure: do not hammer the login until an operator resumes it.
            ~((EmailAccount.status == "paused") & func.coalesce(EmailAccount.status_reason, "").startswith(IMAP_AUTH_REASON)),
        )
    )).scalars().all()
    boxes = [_snapshot(acc) for acc in accounts]
    turn, store = asyncio.Semaphore(PARALLEL), asyncio.Lock()  # one session, so one at a time stores

    async def visit(acc) -> int:
        async with turn:  # held until its reports are stored, so few mailboxes are in memory at once
            try:
                acc = await _unlock(session, store, acc)
                dsns = await asyncio.to_thread(_fetch_dsns, acc)
                async with store:
                    try:
                        for uid, raw in dsns:
                            await _process_or_skip(session, acc, uid, raw)
                    except Exception:
                        await session.rollback()
                        raise
                if dsns:
                    await asyncio.to_thread(_mark_seen, acc, [uid for uid, _ in dsns])
                return len(dsns)
            except ImapAuthError as e:
                async with store:
                    await _pause_for_auth_failure(session, acc, e)
            except mail_oauth.TokenUnavailable as e:  # not the mailbox's fault, so it is not paused
                log.error("bounce poll skipped %s: %s", acc.email, e)
            except Exception:  # one broken mailbox, such as one with an unreadable login, must not stop the others
                log.exception("bounce poll failed for %s", acc.email)
            return 0
    return sum(await asyncio.gather(*(visit(acc) for acc in boxes)))
