"""The operator login (ADR 0007): scrypt password hashes and HMAC-signed, stateless session cookies.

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


def check_credentials(config: AuthConfig, username: str, password: str) -> bool:
    """Constant-time in the username too: a wrong username and a wrong password look the same."""
    same_user = hmac.compare_digest(username.encode(), config.username.encode())
    good_password = verify_password(password, config.password_hash)
    return same_user and good_password


@dataclass(frozen=True)
class Session:
    username: str
    expires_at: datetime


def _sign(config: AuthConfig, payload: str) -> str:
    return _b64(hmac.new(config.session_secret.encode(), payload.encode(), hashlib.sha256).digest())


def issue(config: AuthConfig, now: datetime) -> tuple[str, Session]:
    expires = now + timedelta(hours=config.session_hours)
    payload = _b64(f"{config.username}|{int(expires.timestamp())}".encode())
    return f"{payload}.{_sign(config, payload)}", Session(config.username, expires)


def read(config: AuthConfig, token: str | None, now: datetime) -> Session | None:
    """The session in a cookie value, or None if it is missing, tampered with, expired, or for another user."""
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
    if expires <= now or username != config.username:
        return None
    return Session(username, expires)
