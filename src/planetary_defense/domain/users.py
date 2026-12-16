"""The people who may sign in (ADR 0014): an allow-list of Google accounts, each an admin or a user."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

Role = Literal["admin", "user"]
ROLES: Final[tuple[Role, ...]] = ("admin", "user")

# Deliberately loose: Google decides what a valid address is; this only catches typos like a missing "@".
_EMAIL: Final = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def normalize_email(raw: str) -> str | None:
    """The address in the form it is stored and compared (trimmed, lower case), or None if it isn't one."""
    email = raw.strip().lower()
    return email if len(email) <= 254 and _EMAIL.fullmatch(email) else None


_GMAIL: Final = frozenset({"gmail.com", "googlemail.com"})


def email_key(email: str) -> str:
    """The form two addresses of one inbox share, for a normalized ``email``: Gmail ignores dots before the @, and
    googlemail.com is gmail.com. Matches the ``users.email_key`` column (migration 20261216180000)."""
    name, _, domain = email.partition("@")
    return f"{name.replace('.', '')}@gmail.com" if domain in _GMAIL else email


@dataclass(frozen=True)
class User:
    id: str
    email: str
    role: Role
    active: bool
    created_at: datetime
    last_sign_in_at: datetime | None
    signed_up: bool  # has signed in at least once (Google's account ID is known)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"
