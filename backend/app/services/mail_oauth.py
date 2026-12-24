"""Sign in with Microsoft or Google. The mailbox's owner signs in there, so no password comes here,
and they can take the access back there at any time.

The encrypted login of such a mailbox is {"provider", "refresh_token"} instead of a password.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

import httpx

from app.config import get_settings
from app.crypto import decrypt_secret, encrypt_secret

log = logging.getLogger("champmail.mail_oauth")

TICKET_S = 15 * 60  # from the click to the return
TIMEOUT_S = 15
EARLY_S = 120  # a token is renewed this long before it ends, so none ends in the middle of a visit
# The owner, or their administrator, has to sign in again. Anything else is ours or the provider's to fix.
ENDED = {"invalid_grant", "interaction_required", "login_required", "consent_required"}


@dataclass(frozen=True)
class Provider:
    name: str
    authorize: str
    token: str
    scope: str
    smtp: tuple[str, int]
    imap: tuple[str, int]
    extra: dict = field(default_factory=dict)


PROVIDERS = {
    "microsoft": Provider(
        "Microsoft", "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize",
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/token",
        "offline_access https://outlook.office.com/SMTP.Send https://outlook.office.com/IMAP.AccessAsUser.All",
        ("smtp.office365.com", 587), ("outlook.office365.com", 993), {"prompt": "select_account"}),
    # Google gives a refresh token only with these two.
    "google": Provider(
        "Google", "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
        "https://mail.google.com/", ("smtp.gmail.com", 587), ("imap.gmail.com", 993),
        {"access_type": "offline", "prompt": "consent"}),
}


class Token(str):
    """An access token. It goes where a password goes, and the servers are told that it is one."""


class SignInEnded(Exception):
    """The provider no longer accepts this sign-in: its owner has to sign in again."""


class TokenUnavailable(Exception):
    """No token right now, and not because of the mailbox: it stays as it is."""


class BadReturn(Exception):
    """What came back does not belong to a sign-in that was started here, or came too late."""


def _app(provider: str) -> tuple[str, str]:
    settings = get_settings()
    return (getattr(settings, f"{provider}_client_id").strip(), getattr(settings, f"{provider}_client_secret").strip())


def available() -> list[str]:
    return [p for p in PROVIDERS if all(_app(p))]


def start(provider: str, email: str, redirect_uri: str, wanted: dict) -> tuple[str, str]:
    """(address to send the person to, ticket that their return needs). Nothing is stored here."""
    p = PROVIDERS[provider]
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    ticket = encrypt_secret({"for": "mailbox-sign-in", "provider": provider, "state": state, "verifier": verifier,
                             "redirect_uri": redirect_uri, "until": time.time() + TICKET_S, "wanted": wanted})
    return f"{p.authorize}?" + urlencode({
        "client_id": _app(provider)[0], "response_type": "code", "redirect_uri": redirect_uri, "scope": p.scope,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "login_hint": email, **p.extra,
    }), ticket


def read_ticket(ticket: str, state: str) -> dict:
    try:
        t = decrypt_secret(ticket)
        ours = t["for"] == "mailbox-sign-in" and hmac.compare_digest(t["state"].encode(), state.encode())
    except Exception as e:
        raise BadReturn("This sign-in was not started here. Start it again.") from e
    if not ours:
        raise BadReturn("This sign-in was not started here. Start it again.")
    if t["until"] < time.time():
        raise BadReturn("This sign-in took longer than 15 minutes. Start it again.")
    return t


async def _ask(provider: str, form: dict) -> dict:
    client_id, client_secret = _app(provider)
    if not client_id or not client_secret:
        raise TokenUnavailable(f"sign-in with {PROVIDERS[provider].name} is not set up")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, trust_env=False) as client:
            r = await client.post(PROVIDERS[provider].token,
                                  data={**form, "client_id": client_id, "client_secret": client_secret})
        body = r.json()
        error = body.get("error")
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        raise TokenUnavailable(f"{PROVIDERS[provider].name} did not answer") from e
    if r.status_code == 200 and isinstance(body.get("access_token"), str):
        return body
    # The description can name the person or the tenant, so only the short code is kept.
    if error in ENDED:
        raise SignInEnded(f"{PROVIDERS[provider].name} ended the sign-in ({error})")
    log.error("%s gave no token: %s %s", PROVIDERS[provider].name, r.status_code, str(error)[:60])
    raise TokenUnavailable(f"{PROVIDERS[provider].name} gave no token")


_held: dict[str, tuple[str, float]] = {}  # this process's access tokens, by a digest of their refresh token


def _hold(refresh_token: str, answer: dict) -> Token:
    now = time.time()
    for key in [k for k, (_, until) in _held.items() if until < now]:
        del _held[key]
    try:
        lasts = float(answer.get("expires_in") or 0)
    except (TypeError, ValueError):
        lasts = 0
    if lasts > EARLY_S:
        _held[hashlib.sha256(refresh_token.encode()).hexdigest()] = (answer["access_token"], now + lasts - EARLY_S)
    return Token(answer["access_token"])


async def redeem(ticket: dict, code: str) -> tuple[Token, dict]:
    """(access token, login to store) for the code that the person came back with."""
    provider = ticket["provider"]
    try:
        answer = await _ask(provider, {"grant_type": "authorization_code", "code": code,
                                       "redirect_uri": ticket["redirect_uri"], "code_verifier": ticket["verifier"]})
    except SignInEnded as e:  # here it means that the code was used, or is too old
        raise BadReturn("This sign-in was already used or took too long. Start it again.") from e
    refresh = answer.get("refresh_token")
    if not isinstance(refresh, str):
        raise BadReturn(f"{PROVIDERS[provider].name} gave access for an hour only. Start again and allow all of it.")
    return _hold(refresh, answer), {"provider": provider, "refresh_token": refresh}


def provider_of(stored: str | None) -> str | None:
    """Whose sign-in an encrypted login holds. None for a password, and for one that cannot be read."""
    try:
        login = decrypt_secret(stored)
    except Exception:
        return None
    return login.get("provider") if isinstance(login, dict) else None


async def unlock(stored: str) -> tuple[str, str | None]:
    """(password or access token, new encrypted login to store) for an encrypted login.

    Microsoft gives a new refresh token each time and lets the old one end after 90 days. The old one works until
    then, so only one place needs to store the new one: the reader of bounces, which visits every mailbox.
    """
    login = decrypt_secret(stored)
    if not isinstance(login, dict):
        return login, None
    old = login["refresh_token"]
    held = _held.get(hashlib.sha256(old.encode()).hexdigest())
    if held and held[1] > time.time():
        return Token(held[0]), None
    answer = await _ask(login["provider"], {"grant_type": "refresh_token", "refresh_token": old})
    token, new = _hold(old, answer), answer.get("refresh_token")
    if not isinstance(new, str) or new == old:
        return token, None
    _hold(new, answer)
    return token, encrypt_secret({**login, "refresh_token": new})
