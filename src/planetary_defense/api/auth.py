"""Sign-in with Google (ADR 0014): the OpenID Connect flow, and the HMAC-signed session cookie it ends with.

The flow (authorization code with PKCE, a ``state`` and a ``nonce``):

1. ``GET /api/v1/auth/google`` remembers ``state``, ``nonce``, the PKCE verifier and where to return in a short-lived
   signed cookie, and sends the browser to Google.
2. Google sends it back to ``/api/v1/auth/google/callback`` with a code. The ``state`` must match the cookie; the
   code is exchanged, with the client secret and the verifier, directly with Google's token endpoint over TLS.
3. The ID token from that response names the Google account. Because it comes straight from Google over TLS, its
   claims are checked (issuer, audience, expiry, nonce, verified email) without verifying its signature, as
   OpenID Connect Core 3.1.3.7 allows; it never comes from the browser.
4. The account must be on the allow-list (:class:`UserRepository`); then the session cookie is set.

A session token is ``<payload>.<signature>``: the user ID and expiry, base64url-encoded, signed with HMAC-SHA256
under ``AUTH_SESSION_SECRET``. The user is looked up on every request, so removing or deactivating someone signs
them out at once; rotating the secret signs everyone out. Standard library and ``requests`` only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Protocol
from urllib.parse import urlencode

from planetary_defense.config import AuthConfig
from planetary_defense.domain.users import Role, normalize_email

COOKIE: Final = "astraea_session"
SIGNIN_COOKIE: Final = "astraea_signin"
SIGNIN_PATH: Final = "/api/v1/auth/google"
CALLBACK_PATH: Final = f"{SIGNIN_PATH}/callback"
SIGNIN_TTL: Final = timedelta(minutes=10)

GOOGLE_AUTHORIZE: Final = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN: Final = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS: Final = frozenset({"https://accounts.google.com", "accounts.google.com"})


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(config: AuthConfig, purpose: str, payload: str) -> str:
    message = f"{purpose}\n{payload}".encode()
    return _b64(hmac.new(config.session_secret.encode(), message, hashlib.sha256).digest())


def _seal(config: AuthConfig, purpose: str, data: Mapping[str, Any]) -> str:
    payload = _b64(json.dumps(data, separators=(",", ":")).encode())
    return f"{payload}.{_sign(config, purpose, payload)}"


def _open(config: AuthConfig, purpose: str, token: str | None) -> dict[str, Any] | None:
    if not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".")
    if not hmac.compare_digest(signature, _sign(config, purpose, payload)):
        return None
    try:
        data = json.loads(_unb64(payload))
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def new_session_secret() -> str:
    return secrets.token_urlsafe(48)


# --------------------------------------------------------------------------- sessions


@dataclass(frozen=True)
class Session:
    user_id: str
    email: str
    role: Role
    expires_at: datetime

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def issue(config: AuthConfig, now: datetime, user_id: str) -> tuple[str, datetime]:
    """A session cookie value for ``user_id`` and when it expires."""
    expires = now + timedelta(hours=config.session_hours)
    return _seal(config, "session", {"uid": user_id, "exp": int(expires.timestamp())}), expires


def read(config: AuthConfig, token: str | None, now: datetime) -> tuple[str, datetime] | None:
    """The user ID and expiry in a cookie value, or None if it is missing, tampered with or expired. The caller
    still checks that the user exists and is active."""
    data = _open(config, "session", token)
    try:
        user_id, expires = str(data["uid"]), datetime.fromtimestamp(int(data["exp"]), UTC)  # type: ignore[index]
    except (TypeError, KeyError, ValueError, OverflowError):
        return None
    return (user_id, expires) if expires > now else None


# --------------------------------------------------------------------------- where to go afterwards


def safe_next(raw: str | None) -> str:
    """Only a path on this site (no open redirect), never the login page; like ``safeNext`` in nav.js."""
    if not raw or not raw.startswith("/") or raw.startswith(("//", "/\\")):
        return "/"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw) or raw.startswith("/login.html"):
        return "/"
    return raw


# --------------------------------------------------------------------------- the Google flow


@dataclass(frozen=True)
class SignInStart:
    state: str
    nonce: str
    verifier: str
    next: str


def redirect_uri(config: AuthConfig) -> str:
    return f"{config.public_url}{CALLBACK_PATH}"


def start(config: AuthConfig, now: datetime, next_path: str | None) -> tuple[str, str]:
    """Google's sign-in URL, and the signed cookie value that remembers this attempt for :func:`resume`."""
    begun = SignInStart(secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48),
                        safe_next(next_path))
    challenge = _b64(hashlib.sha256(begun.verifier.encode()).digest())
    query = urlencode({"client_id": config.google_client_id, "redirect_uri": redirect_uri(config),
                       "response_type": "code", "scope": "openid email", "state": begun.state,
                       "nonce": begun.nonce, "code_challenge": challenge, "code_challenge_method": "S256",
                       "prompt": "select_account"})
    cookie = _seal(config, "signin", {"state": begun.state, "nonce": begun.nonce, "verifier": begun.verifier,
                                      "next": begun.next, "exp": int((now + SIGNIN_TTL).timestamp())})
    return f"{GOOGLE_AUTHORIZE}?{query}", cookie


def resume(config: AuthConfig, cookie: str | None, state: str | None, now: datetime) -> SignInStart | None:
    """The attempt this callback belongs to, or None: no cookie, tampered with, older than 10 minutes, or a
    ``state`` that doesn't match (a callback this browser didn't start)."""
    data = _open(config, "signin", cookie)
    try:
        begun = SignInStart(str(data["state"]), str(data["nonce"]), str(data["verifier"]),  # type: ignore[index]
                            safe_next(str(data["next"])))  # type: ignore[index]
        expired = int(data["exp"]) <= now.timestamp()  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        return None
    if expired or not state or not hmac.compare_digest(state.encode(), begun.state.encode()):
        return None
    return begun


class SignInFailed(Exception):
    """Google's answer can't be used; the message is for the server log, not the browser."""


class GoogleTokens(Protocol):
    def __call__(self, config: AuthConfig, code: str, verifier: str) -> Mapping[str, Any]:
        """The claims of the ID token Google's token endpoint returns for this code."""
        ...


def exchange_code(config: AuthConfig, code: str, verifier: str) -> Mapping[str, Any]:  # pragma: no cover - network
    """:class:`GoogleTokens` against Google itself."""
    import requests

    try:
        response = requests.post(GOOGLE_TOKEN, timeout=10, data={
            "code": code, "client_id": config.google_client_id, "client_secret": config.google_client_secret,
            "redirect_uri": redirect_uri(config), "grant_type": "authorization_code", "code_verifier": verifier})
    except requests.RequestException as exc:
        raise SignInFailed(f"Google's token endpoint could not be reached: {type(exc).__name__}") from exc
    if response.status_code != 200:
        error = ""
        try:
            error = str(response.json().get("error", ""))
        except ValueError:
            pass
        raise SignInFailed(f"Google's token endpoint answered {response.status_code} {error}".rstrip())
    return id_token_claims(str(response.json().get("id_token", "")))


def id_token_claims(id_token: str) -> dict[str, Any]:
    """The claims of an ID token from Google's token endpoint (see the module docstring for why unverified)."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise SignInFailed("Google's answer had no usable ID token")
    try:
        claims = json.loads(_unb64(parts[1]))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SignInFailed("Google's ID token could not be read") from exc
    if not isinstance(claims, dict):
        raise SignInFailed("Google's ID token could not be read")
    return claims


def identity(config: AuthConfig, claims: Mapping[str, Any], nonce: str, now: datetime) -> tuple[str, str]:
    """``(Google account ID, normalized email)`` from checked ID token claims.

    Raises:
        SignInFailed: wrong issuer, audience or nonce, expired, or the email isn't verified by Google.
    """
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise SignInFailed("ID token from an unexpected issuer")
    audience = claims.get("aud")
    if audience != config.google_client_id and not (isinstance(audience, list) and
                                                     config.google_client_id in audience):
        raise SignInFailed("ID token for another client")
    try:
        expired = float(claims.get("exp", 0)) <= now.timestamp()
    except (TypeError, ValueError):
        expired = True
    if expired:
        raise SignInFailed("ID token expired")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise SignInFailed("ID token for another sign-in (nonce)")
    if claims.get("email_verified") is not True:
        raise SignInFailed("Google hasn't verified this account's email")
    subject, email = str(claims.get("sub") or ""), normalize_email(str(claims.get("email") or ""))
    if not subject or email is None:
        raise SignInFailed("ID token without an account ID or email")
    return subject, email


#: What the login page says for each way a sign-in can end without a session (``/login.html?error=...``).
SIGNIN_ERRORS: Final[dict[str, str]] = {
    "not_invited": "This Google account isn't on the ASTRAEA list. Ask an admin to add your email.",
    "full": "ASTRAEA has no room for new accounts right now. Try again later.",
    "full_today": "ASTRAEA has taken all the new accounts it can for today. Try again tomorrow.",
    "inactive": "Your ASTRAEA access is paused. Ask an admin.",
    "cancelled": "Sign-in was cancelled.",
    "expired": "That sign-in took too long or was started elsewhere. Try again.",
    "failed": "Google sign-in didn't work. Try again in a moment.",
    "limited": "Too many sign-in attempts. Wait a minute and try again.",
}


def continue_page(target: str) -> str:
    """A page that moves on to ``target`` (a safe path) from this site, so the browser treats the next request as
    same-site and sends the SameSite=Strict session cookie (a redirect straight from Google's would not)."""
    from html import escape

    url = escape(safe_next(target), quote=True)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="refresh" '
            f'content="0;url={url}"><meta name="robots" content="noindex"><title>ASTRAEA</title></head>'
            f'<body><p><a href="{url}">Continue to ASTRAEA</a></p></body></html>')

