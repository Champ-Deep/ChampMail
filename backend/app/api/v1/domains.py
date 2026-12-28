"""Sending domains. Response keys are fixed by the client, plus the health and send-accounting fields; ids and the operator gate are extras."""
import logging
import os
import re
from datetime import datetime, timedelta
from uuid import UUID
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import get_session, require_api_key
from app.models.domain import Domain
from app.models.email_account import EmailAccount
from app.models.health import DomainHealthDaily
from app.services import cloudflare_dns, domain_health, mail_login
from app.services.send import CANARY_DAILY_CAP
from app.services.inboxkit.client import InboxKitAPIError, get_client

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/domains", tags=["Domains"], dependencies=[Depends(require_api_key)])

_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SENDABLE = {"ready", "sending", "warming", "active"}  # the client's names plus our logical states
# A row is stored before its paid order is sent. `ordering`: sent, no answer yet. `unconfirmed`: the answer was
# lost, so the domain may be paid for. Both block a second order; an InboxKit webhook adopts either by name.
ORDERING, UNCONFIRMED = "ordering", "unconfirmed"
_ORDER_TAKES_AT_MOST = timedelta(minutes=10)  # an `ordering` row older than this belongs to a request that died
_DEFAULT_USERNAMES = ["alex", "sam", "jordan", "casey", "riley", "morgan", "taylor"]


class DomainCreate(BaseModel):
    domain: str
    brand_id: str = Field(min_length=1, max_length=64)
    mailbox_count: int = Field(ge=1, le=50)
    usernames: Optional[list[str]] = None

    @field_validator("domain")
    @classmethod
    def _domain(cls, v: str) -> str:
        v = v.strip().lower()
        if not _DOMAIN_RE.match(v):
            raise ValueError("not a valid domain name")
        return v

    @model_validator(mode="after")
    def _usernames(self):
        if self.usernames is not None:
            if len(self.usernames) != self.mailbox_count:
                raise ValueError("usernames must have exactly mailbox_count entries")
            self.usernames = [u.strip().lower() for u in self.usernames]
            if len(set(self.usernames)) != len(self.usernames) or not all(map(_USERNAME_RE.match, self.usernames)):
                raise ValueError("usernames must be unique and look like mailbox local-parts")
        return self


class StatusPatch(BaseModel):
    status: Literal["active", "paused", "retired"]
    reason: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _reason(self):
        if self.status != "active" and not (self.reason or "").strip():
            raise ValueError("reason is required when pausing or retiring")
        return self


def _today():
    return datetime.utcnow().date()


def serialize_domain(d: Domain, mailboxes: list[EmailAccount], health: Optional[DomainHealthDaily] = None) -> dict:
    today = _today()
    dns_ok = bool(d.spf_verified and d.dkim_verified and d.dmarc_verified)
    problem = (
        f"domain {d.send_status}" if d.send_status != "active"
        else "auto-paused" if d.paused
        else "listed on a DNSBL" if d.blacklisted
        else f"status is {d.status}" if (d.status or "").lower() not in _SENDABLE
        else None if dns_ok
        else "SPF, DKIM and DMARC are not all verified"
    )
    out = {
        "id": str(d.id),
        "domain": d.domain_name,
        "status": d.status or "unknown",
        "spfVerified": bool(d.spf_verified),
        "dkimVerified": bool(d.dkim_verified),
        "dmarcVerified": bool(d.dmarc_verified),
        "healthy": problem is None,
        "send_status": d.send_status,
        "send_status_reason": d.send_status_reason,
        "brand_id": d.brand_id,
        "tracking_subdomain": d.tracking_subdomain,
        "dnsbl_listed": d.blacklisted,
        "complaint_rate": d.complaint_rate,
        "hard_bounce_rate": d.bounce_rate,
        "sends_today": sum(m.sent_today for m in mailboxes if m.sent_today_date == today),
        "cap": sum(m.daily_send_limit for m in mailboxes),
        "canary_sends_today": d.canary_sends_today if d.canary_sends_date == today else 0,
        "canary_cap": CANARY_DAILY_CAP,
        # From the daily health job (null until it has run for this domain).
        "dnsbl_lists": list(health.dnsbl_listed) if health else [],
        # True when a list refused or failed to answer on the latest run, so dnsbl_listed false is not evidence of clean.
        "dnsbl_unknown": "dnsbl_unknown" in health.source.split("+") if health else None,
        "dmarc_policy": health.dmarc_policy if health else None,
        "mta_sts_ok": health.mta_sts_ok if health else None,
        "dmarc_aligned": health.dmarc_aligned if health else None,
        "postmaster_spam_rate": health.postmaster_spam_rate if health else None,
        "postmaster_reputation": health.postmaster_reputation if health else None,
        "health_checked_at": health.checked_at.isoformat() if health else None,
        "dns_status": d.dns_status,
    }
    if problem:  # TS `reason?: string`: absent when healthy, never null
        out["reason"] = problem
    return out


async def _mailboxes_by_domain(session: AsyncSession, domains: list[Domain]) -> dict:
    by: dict = {d.id: [] for d in domains}
    if by:
        rows = await session.execute(select(EmailAccount).where(EmailAccount.domain_id.in_(by)))
        for m in rows.scalars():
            by[m.domain_id].append(m)
    return by


@router.get("")
async def list_domains(session: AsyncSession = Depends(get_session)) -> list[dict]:
    domains = list((await session.execute(select(Domain).order_by(Domain.domain_name))).scalars())
    by = await _mailboxes_by_domain(session, domains)
    health = await domain_health.latest(session, [d.id for d in domains])
    return [serialize_domain(d, by[d.id], health.get(d.id)) for d in domains]


# InboxKit's name for each part, and the setting that holds it.
_CONTACT = {"first_name": "FIRST_NAME", "last_name": "LAST_NAME", "email": "EMAIL", "phone": "PHONE",
            "address_line1": "ADDRESS", "city": "CITY", "state": "STATE", "postal_code": "ZIP", "country": "COUNTRY"}


def _contact() -> dict:
    """Who a domain is registered to. Never a stand-in: a registration in a made-up name can be taken away."""
    contact = {k: os.environ.get(f"INBOXKIT_CONTACT_{v}", "").strip() for k, v in _CONTACT.items()}
    missing = [f"INBOXKIT_CONTACT_{v}" for k, v in _CONTACT.items() if not contact[k]]
    if missing:
        raise HTTPException(503, f"No contact to register a domain to. Set {', '.join(missing)}")
    return contact


def _in_doubt(d: Domain) -> bool:
    return d.status == UNCONFIRMED or (d.status == ORDERING and d.created_at < datetime.utcnow() - _ORDER_TAKES_AT_MOST)


async def _refused(session: AsyncSession, d: Domain) -> None:
    """InboxKit took no order. Forget the row, unless a webhook has shown otherwise."""
    await session.execute(delete(Domain).where(Domain.id == d.id, Domain.status == ORDERING))
    await session.commit()


def _first(order) -> dict:
    row = order[0] if isinstance(order, list) and order else order
    return row if isinstance(row, dict) else {}


@router.post("", status_code=201)
async def create_domain(body: DomainCreate, session: AsyncSession = Depends(get_session)) -> dict:
    client = get_client()
    if not client.configured:
        raise HTTPException(503, "InboxKit is not configured (INBOXKIT_API_KEY / INBOXKIT_WORKSPACE_ID)")
    contact = _contact()  # before anything is stored or paid
    known = (await session.execute(select(Domain).where(Domain.domain_name == body.domain))).scalar_one_or_none()
    if known is not None and _in_doubt(known):
        raise HTTPException(409, "an earlier order for this domain was never confirmed and may be paid. "
                                 "Look in InboxKit; if it is not there, release the domain and order again")
    if known is not None:
        raise HTTPException(409, "domain already exists")
    usernames = body.usernames or [
        _DEFAULT_USERNAMES[i] if i < len(_DEFAULT_USERNAMES) else f"outreach{i + 1}"
        for i in range(body.mailbox_count)
    ]

    # Committed before the paid call, so that no second request can order the same domain while this one waits or
    # after its answer is lost. Only a clear refusal takes the row away again.
    d = Domain(
        domain_name=body.domain, brand_id=body.brand_id, status=ORDERING,
        tracking_subdomain=f"track.{body.domain}",  # full host, the per-domain tracking subdomain
        inboxkit_workspace_uid=client._workspace_id,
    )
    session.add(d)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "domain already exists")
    try:
        order = await client.create_order(
            body.domain, usernames, contact,
            redirect_url=os.environ.get("INBOXKIT_DEFAULT_REDIRECT_URL") or f"https://{body.domain}",
            platform=os.environ.get("INBOXKIT_MAILBOX_PLATFORM") or "google",
        )
    except InboxKitAPIError as e:
        logger.error("inboxkit order for %s failed: %s", body.domain, e)
        if 400 <= e.status < 500 and e.status != 408:
            await _refused(session, d)
            raise HTTPException(502, f"InboxKit order failed: HTTP {e.status}")
        await session.execute(update(Domain).where(Domain.id == d.id, Domain.status == ORDERING).values(status=UNCONFIRMED))
        await session.commit()
        raise HTTPException(502, "InboxKit did not confirm the order. It may have been placed, so this domain cannot be "
                                 "ordered again until you have looked in InboxKit and released it")
    row = _first(order)
    order_uid = row.get("uid") or row.get("id") or row.get("order_id")
    if not order_uid and row.get("message"):  # a refused domain comes back with 201 and a reason
        logger.error("inboxkit refused the order for %s: %s", body.domain, row["message"])
        await _refused(session, d)
        raise HTTPException(502, f"InboxKit refused the order: {row['message']}")
    await session.refresh(d, with_for_update=True)  # a webhook may have moved it on while the order was answered
    d.inboxkit_order_uid = order_uid
    if d.status == ORDERING:
        d.status = "ordered"
    domains = row.get("domains") or []
    if domains and isinstance(domains[0], dict):  # else the domain webhook adopts the row by name
        d.inboxkit_domain_uid = domains[0].get("uid")
    await session.commit()  # the paid order is recorded before any DNS work, so a DNS failure cannot orphan it

    dkim = [(r["name"], r["value"]) for r in ((domains[0] if domains and isinstance(domains[0], dict) else {}).get("dkim_records") or [])
            if isinstance(r, dict) and r.get("name") and r.get("value")]  # shortcut: InboxKit's DKIM field name is unverified, none means no DKIM records
    try:
        made = await cloudflare_dns.provision(body.domain, body.brand_id, os.environ.get("INBOXKIT_MAILBOX_PLATFORM") or "google", dkim)
    except cloudflare_dns.CloudflareError as e:
        d.dns_status = "failed"
        await session.commit()
        logger.error("cloudflare dns for %s failed and was rolled back: %s", body.domain, e)
        raise HTTPException(502, {"error": f"Cloudflare DNS failed and was rolled back: {e}", "order_uid": d.inboxkit_order_uid,
                                  "domain_id": str(d.id)})
    if made is not None:
        if await cloudflare_dns.wait_propagated(body.domain):
            cloudflare_dns.mark_propagated(d)
        else:
            d.dns_status = "pending"  # the worker promotes it to ready once both public resolvers see the records
        await session.commit()
    return {**serialize_domain(d, []), "order_uid": d.inboxkit_order_uid, "mailbox_count": body.mailbox_count}


class Release(BaseModel):
    reason: str = Field(min_length=1, max_length=400)


@router.post("/{domain_id}/release")
async def release_domain(domain_id: str, body: Release, session: AsyncSession = Depends(get_session)) -> dict:
    """Operator only: take a domain with its connected mailboxes from a brand, so its real owner can connect it.

    Also for an order InboxKit never confirmed, once the operator has seen that it is not there: the domain can then be
    ordered again. The rows stay for their history, under a name no domain can have. Their logins are erased.
    """
    try:
        d = await session.get(Domain, UUID(domain_id), with_for_update=True)
    except ValueError:
        d = None
    if d is None:
        raise HTTPException(404, "domain not found")
    if "#" in d.domain_name:
        raise HTTPException(409, "already released")
    if d.infra_provider != mail_login.OWN:
        if not _in_doubt(d):
            raise HTTPException(409, "only a domain its brand connected itself, or an order that was never confirmed, can be released")
        if (await session.execute(select(EmailAccount.id).where(
                EmailAccount.domain_id == d.id, EmailAccount.platform != mail_login.OWN).limit(1))).first():
            raise HTTPException(409, "InboxKit has delivered mailboxes for this domain, so the order went through")
    mark, reason = f"#released-{d.id.hex[:8]}", f"released: {body.reason}"
    for m in (await session.execute(select(EmailAccount).where(EmailAccount.domain_id == d.id))).scalars():
        m.email = m.name = f"{m.email}{mark}"
        m.status, m.status_reason, m.is_active = "retired", reason, False
        m.smtp_password_encrypted = m.imap_password_encrypted = None
    d.domain_name, d.tracking_subdomain = f"{d.domain_name}{mark}", None
    d.send_status, d.send_status_reason = "retired", reason
    await session.commit()
    return serialize_domain(d, (await _mailboxes_by_domain(session, [d]))[d.id])


@router.patch("/{domain_id}")
async def patch_domain(domain_id: str, body: StatusPatch, session: AsyncSession = Depends(get_session)) -> dict:
    try:
        d = await session.get(Domain, UUID(domain_id))
    except ValueError:
        d = None
    if d is None:
        raise HTTPException(404, "domain not found")
    if d.send_status == "retired" and body.status != "retired":
        raise HTTPException(409, "retired is terminal")
    # Domain and mailbox holds are independent; the atomic claim enforces both.
    d.send_status, d.send_status_reason = body.status, body.reason
    await session.commit()
    mailboxes = (await _mailboxes_by_domain(session, [d]))[d.id]
    return serialize_domain(d, mailboxes)
