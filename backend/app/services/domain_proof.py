"""Proof that a brand controls a domain: a TXT record only the domain's DNS can hold.

A mailbox login proves nothing about the domain, because the caller names the servers that check it.
"""
from __future__ import annotations

from typing import Optional

from app.crypto import keyed_digest
from app.services.mx_checks import resolver_lookup

lookup = resolver_lookup()


def record(brand_id: str, domain: str) -> dict:
    """The TXT record this brand has to publish. It differs per brand, so nobody can use another one's."""
    return {"type": "TXT", "name": f"_champmail.{domain}",
            "value": "champmail-verify=" + keyed_digest("domain-proof", brand_id, domain)[:40]}


async def published(brand_id: str, domain: str) -> Optional[bool]:
    """True or False, or None when DNS itself gave no answer."""
    want = record(brand_id, domain)
    found = await lookup(want["name"], "TXT")
    return None if found is None else want["value"] in (t.strip() for t in found)
