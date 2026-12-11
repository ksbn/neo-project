"""The operator login (ADR 0007): scrypt password hashes and HMAC-signed, stateless session cookies.

Besides the operator there may be a shared demo account (``AuthConfig.demo_*``) with the same rights and an
optional last day; its sessions never outlive that day.

Standard library only. A session token is ``<payload>.<signature>``: the payload is the username and the
expiry (Unix seconds), base64url-encoded; the signature is HMAC-SHA256 over the payload with
``AUTH_SESSION_SECRET``. Nothing is stored server-side, so rotating the secret signs everyone out.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from planetary_defense.config import AuthConfig

COOKIE: Final = "astraea_session"
SCRYPT_N: Final = 2**14
SCRYPT_R: Final = 8
SCRYPT_P: Final = 1


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """``scrypt:N:r:p:salt:hash`` for AUTH_PASSWORD_HASH. ``:`` rather than the usual ``$``: shells and env
    files expand ``$...``, which silently mangled the value."""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split(":")
        if scheme != "scrypt":
            return False
        expected = _unb64(digest)
        actual = hashlib.scrypt(password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def check_credentials(config: AuthConfig, username: str, password: str) -> str | None:
    """The account these credentials belong to, or None. Ignores the demo's end date (see :func:`issue`).

    Every account's password is checked whatever the username, so a wrong username, a wrong password and the
    other account's name all take the same time.
    """
    found = None
    for account, stored in config.accounts():
        same_user = hmac.compare_digest(username.encode(), account.encode())
        if verify_password(password, stored) and same_user:
            found = account
    return found


@dataclass(frozen=True)
class Session:
    username: str
    expires_at: datetime


def _sign(config: AuthConfig, payload: str) -> str:
    return _b64(hmac.new(config.session_secret.encode(), payload.encode(), hashlib.sha256).digest())


def issue(config: AuthConfig, now: datetime, username: str | None = None) -> tuple[str, Session]:
    """A session for ``username`` (default: the operator), ending no later than the account does."""
    username = username or config.username
    expires = now + timedelta(hours=config.session_hours)
    ends = config.ends_at(username)
    if ends is not None:
        expires = min(expires, ends)
    payload = _b64(f"{username}|{int(expires.timestamp())}".encode())
    return f"{payload}.{_sign(config, payload)}", Session(username, expires)


def read(config: AuthConfig, token: str | None, now: datetime) -> Session | None:
    """The session in a cookie value, or None if it is missing, tampered with, expired, for an account that no
    longer exists (a renamed operator, a removed demo), or for a demo account past its last day."""
    if not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".")
    if not hmac.compare_digest(signature, _sign(config, payload)):
        return None
    try:
        username, expiry = _unb64(payload).decode().rsplit("|", 1)
        expires = datetime.fromtimestamp(int(expiry), UTC)
    except (ValueError, UnicodeDecodeError):
        return None
    ends = config.ends_at(username)
    if expires <= now or username not in {account for account, _ in config.accounts()} or (
            ends is not None and ends <= now):
        return None
    return Session(username, expires)
