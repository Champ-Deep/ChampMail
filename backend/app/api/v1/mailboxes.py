"""Mailboxes. Response keys mirror Harbinger's MailboxStatus (email, status) plus health and accounting."""
import re
from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, StrictInt, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import get_session, require_api_key
from app.api.v1.domains import _DOMAIN_RE, _USERNAME_RE, StatusPatch, _today
from app.config import get_settings
from app.crypto import encrypt_secret
from app.models.domain import Domain
from app.models.email_account import EmailAccount
from app.services import domain_proof, mail_login

router = APIRouter(prefix="/mailboxes", tags=["Mailboxes"], dependencies=[Depends(require_api_key)])


def serialize_mailbox(m: EmailAccount, d: Optional[Domain]) -> dict:
    status, reason = m.status, m.status_reason
    if status == "active" and d is not None and d.send_status != "active":
        status, reason = d.send_status, d.send_status_reason
    return {
        "id": str(m.id),
        "email": m.email,
        # A consumer reading only {email, status} must see a gated mailbox as such.
        "status": status if status != "active" else ("active" if m.is_active else "pending"),
        "status_reason": reason,
        "domain": d.domain_name if d else None,
        # Per-mailbox health is not collected yet (M2): null means unknown, not clean.
        "dnsbl_listed": d.blacklisted if d else None,
        "complaint_rate": None,
        "hard_bounce_rate": None,
        "sends_today": m.sent_today if m.sent_today_date == _today() else 0,
        "cap": m.daily_send_limit,
    }


@router.get("")
async def list_mailboxes(domain: Optional[str] = None, session: AsyncSession = Depends(get_session)) -> list[dict]:
    q = select(EmailAccount, Domain).outerjoin(Domain, EmailAccount.domain_id == Domain.id).order_by(EmailAccount.email)
    if domain:
        q = q.where(Domain.domain_name == domain.strip().lower())
    return [serialize_mailbox(m, d) for m, d in (await session.execute(q)).all()]


# One owner cannot hold a domain that millions share: its health would be everyone's.
# Sledgehammer holds the same rule for its do-not-contact list.
PUBLIC_DOMAINS = re.compile(
    r"(gmail|googlemail|yahoo|ymail|rocketmail|outlook|hotmail|live|msn|aol|icloud|gmx|yandex|protonmail)"
    r"\.(com?\.)?[a-z]{2,3}|me\.com|mac\.com|mail\.com|mail\.ru|proton\.me|pm\.me|zoho\.com|rediffmail\.com"
    r"|hey\.com|fastmail\.com|qq\.com|163\.com|web\.de")


class MailboxCreate(BaseModel):
    """A mailbox its owner already has. It is stored only after both servers accept the login."""
    brand_id: str = Field(min_length=1, max_length=64)
    email: str = Field(max_length=254)
    smtp_host: str = Field(max_length=253)
    smtp_port: StrictInt = 587
    imap_host: str = Field(max_length=253)
    imap_port: StrictInt = 993
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=500)
    cap: StrictInt = Field(default=5, ge=1, le=200)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        local, _, domain = v.strip().lower().rpartition("@")
        if not _USERNAME_RE.match(local) or not _DOMAIN_RE.match(domain):
            raise ValueError("not a valid mailbox address")
        return f"{local}@{domain}"

    @field_validator("smtp_host", "imap_host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip().lower()
        if not _DOMAIN_RE.match(v) and not get_settings().allow_private_mail_hosts:
            raise ValueError("not a valid host name")
        return v

    @model_validator(mode="after")
    def _ports(self):
        if not get_settings().allow_private_mail_hosts and (self.smtp_port not in (465, 587) or self.imap_port != 993):
            raise ValueError("use SMTP port 465 or 587 and IMAP port 993")
        return self


def _refuse(status: int, code: str, detail: str, **extra) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code, **extra}, status_code=status)


async def _existing(session: AsyncSession, body: MailboxCreate, domain: str):
    """(domain row, mailbox row, refusal). A domain and its mailboxes belong to one brand."""
    d = (await session.execute(select(Domain).where(Domain.domain_name == domain))).scalar_one_or_none()
    m = (await session.execute(
        select(EmailAccount).where(func.lower(EmailAccount.email) == body.email))).scalars().first()
    if d is not None and d.brand_id != body.brand_id:
        return d, m, _refuse(409, "domain_taken", "another brand already sends from this domain")
    if d is not None and d.send_status == "retired":
        return d, m, _refuse(409, "domain_retired", "this domain was retired and cannot send again")
    if m is not None and (m.platform != mail_login.OWN or m.status == "retired"):
        return d, m, _refuse(409, "mailbox_exists", "this mailbox is already here")
    return d, m, None


@router.post("", status_code=201)
async def connect_mailbox(body: MailboxCreate, session: AsyncSession = Depends(get_session)):
    """Connect the owner's own SMTP and IMAP mailbox, or give a connected one a new password."""
    domain = body.email.rpartition("@")[2]
    if PUBLIC_DOMAINS.fullmatch(domain):
        return _refuse(422, "public_domain", "use a mailbox on your own domain, not a free mail address")
    known, _, refusal = await _existing(session, body, domain)
    if refusal:
        return refusal
    await session.rollback()  # do not hold a connection while DNS and two mail servers answer
    if known is None and not get_settings().allow_private_mail_hosts:  # local test domains have no DNS
        proven = await domain_proof.published(body.brand_id, domain)
        if proven is None:
            return _refuse(503, "dns_unavailable", "the domain's DNS did not answer, try again in a minute")
        if not proven:
            return _refuse(422, "domain_unproven", f"Show that {domain} is yours: add the TXT record to its DNS",
                           record=domain_proof.record(body.brand_id, domain))
    password = body.password.get_secret_value()
    try:
        await mail_login.sign_in(smtp=(body.smtp_host, body.smtp_port), imap=(body.imap_host, body.imap_port),
                                 username=body.username, password=password)
    except mail_login.LoginFailed as e:
        return _refuse(422, e.code, e.detail)

    d, m, refusal = await _existing(session, body, domain)  # again: the world moved during the login
    if refusal:
        return refusal
    now = datetime.utcnow()
    if d is None:
        d = Domain(domain_name=domain, brand_id=body.brand_id, status="active", infra_provider=mail_login.OWN,
                   tracking_subdomain=f"track.{domain}")
        session.add(d)
    try:
        await session.flush()
        if m is None:
            m = EmailAccount(name=body.email, email=body.email, platform=mail_login.OWN, domain_id=d.id,
                             status="active", daily_send_limit=body.cap)
            session.add(m)
        elif m.status == "paused" and (m.status_reason or "").startswith("imap_auth_failed"):
            m.status, m.status_reason = "active", None  # paused only because the old password stopped working
        secret = encrypt_secret(password)
        m.smtp_host, m.smtp_port, m.smtp_username, m.smtp_password_encrypted = (
            body.smtp_host, body.smtp_port, body.username, secret)
        m.imap_host, m.imap_port, m.imap_username, m.imap_password_encrypted = (
            body.imap_host, body.imap_port, body.username, secret)
        m.imap_use_ssl = body.imap_port == 993
        m.smtp_verified = m.imap_verified = m.credentials_persisted = True
        m.smtp_verified_at = m.imap_verified_at = now
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return _refuse(409, "domain_taken", "this domain was added at the same moment, try again")
    return {**serialize_mailbox(m, d), "domain_id": str(d.id)}


class MailboxPatch(BaseModel):
    """{cap} alone is the warm-up ramp: status and reason stay as they are. {status, reason[, cap]} as before."""
    cap: Optional[StrictInt] = Field(default=None, ge=1, le=200)
    status: Optional[Literal["active", "paused", "retired"]] = None
    reason: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _shape(self):
        if self.cap is None and self.status is None:
            raise ValueError("cap or status is required")
        if self.status is not None:  # same reason rule as the domain/mailbox status patch
            StatusPatch(status=self.status, reason=self.reason)
        return self


@router.patch("/{mailbox_id}")
async def patch_mailbox(mailbox_id: str, body: MailboxPatch, session: AsyncSession = Depends(get_session)) -> dict:
    try:
        m = await session.get(EmailAccount, UUID(mailbox_id))
    except ValueError:
        m = None
    if m is None:
        raise HTTPException(404, "mailbox not found")
    if body.status is not None:
        if m.status == "retired" and body.status != "retired":
            raise HTTPException(409, "retired is terminal")
        m.status, m.status_reason = body.status, body.reason
    if body.cap is not None:
        m.daily_send_limit = body.cap
    await session.commit()
    d = await session.get(Domain, m.domain_id) if m.domain_id else None
    return serialize_mailbox(m, d)
