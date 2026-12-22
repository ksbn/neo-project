"""The ``users`` table: the allow-list of people who may sign in with Google (ADR 0014).

An admin adds an email; the person's Google account is bound to that row at their first sign-in (by Google's
account ID, ``google_sub``, which never changes), so later sign-ins match on the ID, not on the address. The first
admin (``AUTH_ADMIN_EMAIL``) needs no row in advance: their first sign-in creates it, and every sign-in keeps it
an active admin, so a deployment can't lock its admin out.

With open sign-up (ADR 0017) a Google account that has no row gets one at its first sign-in, as a user, while the
table has fewer rows than the limit. Paused accounts stay paused: only an admin can let them back in.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from planetary_defense.domain.errors import NotFound, ProtectedUser, SignUpFull, SignUpsToday, UserExists
from planetary_defense.domain.users import Role, User, email_key
from planetary_defense.infrastructure.repository import _storage_error

_COLUMNS: Final = "id::text, email, role, active, created_at, last_sign_in_at, google_sub IS NOT NULL"


def _user(row: Sequence[Any]) -> User:
    return User(*row)


def _uuid(user_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(user_id)
    except ValueError:
        return None


class UserRepository:
    def __init__(self, conn: psycopg.Connection, *, admin_email: str | None = None) -> None:
        self._conn = conn
        self._admin_key = email_key(admin_email) if admin_email else None

    def _is_first_admin(self, email: str) -> bool:
        return self._admin_key is not None and email_key(email) == self._admin_key

    # ----------------------------------------------------------- reading

    def get(self, user_id: str) -> User | None:
        key = _uuid(user_id)
        if key is None:
            return None
        try:
            with self._conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM users WHERE id = %s", (key,))
                row = cur.fetchone()
        except psycopg.Error as exc:
            raise _storage_error("Reading a user", exc) from exc
        return _user(row) if row else None

    def first_admin(self) -> User | None:
        """The ``AUTH_ADMIN_EMAIL`` user, once they have signed in (or been added); None otherwise."""
        if self._admin_key is None:
            return None
        try:
            with self._conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM users WHERE email_key = %s", (self._admin_key,))
                row = cur.fetchone()
        except psycopg.Error as exc:
            raise _storage_error("Reading a user", exc) from exc
        return _user(row) if row else None

    def all(self) -> list[User]:
        try:
            with self._conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM users ORDER BY role, email")
                return [_user(r) for r in cur.fetchall()]
        except psycopg.Error as exc:
            raise _storage_error("Listing users", exc) from exc

    # ----------------------------------------------------------- signing in

    def sign_in(self, google_sub: str, email: str, now: datetime, *, sign_up_limit: int | None = None,
                sign_ups_per_day: int | None = None) -> User | None:
        """The account this Google identity belongs to, with its last sign-in set to ``now``; None if it isn't on
        the allow-list. An inactive account is returned too (the caller refuses it), so it can be told apart.

        ``email`` must be normalized and verified by Google. A known account follows its Google address if it
        changes, unless another account already has that address.

        ``sign_up_limit`` (open sign-up, ADR 0017): an account not on the list is added as a user while the table
        has fewer rows than this, and fewer than ``sign_ups_per_day`` accounts signed themselves up in the 24 hours
        before ``now`` (invited accounts don't count); None if another account already has the address.

        Raises:
            SignUpFull: open sign-up is on and the table already has ``sign_up_limit`` rows.
            SignUpsToday: open sign-up is on and ``sign_ups_per_day`` accounts signed up in the last 24 hours.
        """
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(f"SELECT {_COLUMNS} FROM users WHERE google_sub = %s FOR UPDATE", (google_sub,))
                row = cur.fetchone()
                if row is None:  # first sign-in: claim the invitation for this address
                    cur.execute(f"UPDATE users SET google_sub = %s WHERE email_key = %s AND google_sub IS NULL "
                                f"RETURNING {_COLUMNS}", (google_sub, email_key(email)))
                    row = cur.fetchone()
                if row is None and self._is_first_admin(email):
                    cur.execute(f"INSERT INTO users (email, google_sub, role) VALUES (%s, %s, 'admin') "
                                f"ON CONFLICT (email_key) DO NOTHING RETURNING {_COLUMNS}", (email, google_sub))
                    row = cur.fetchone()
                if row is None and sign_up_limit is not None:
                    row = self._sign_up(cur, google_sub, email, now, sign_up_limit, sign_ups_per_day)
                if row is None:
                    return None
                user = _user(row)
                cur.execute("UPDATE users SET last_sign_in_at = %s, "
                            "email = CASE WHEN NOT EXISTS "
                            "(SELECT 1 FROM users o WHERE o.email_key = %s AND o.id <> users.id) "
                            "THEN %s ELSE email END "
                            f"WHERE id = %s RETURNING {_COLUMNS}", (now, email_key(email), email, uuid.UUID(user.id)))
                user = _user(cur.fetchone() or row)
                if self._is_first_admin(user.email) and (not user.active or user.role != "admin"):
                    cur.execute(f"UPDATE users SET role = 'admin', active = TRUE WHERE id = %s "
                                f"RETURNING {_COLUMNS}", (uuid.UUID(user.id),))
                    user = _user(cur.fetchone() or row)
                return user
        except psycopg.Error as exc:
            raise _storage_error("Signing in", exc) from exc

    @staticmethod
    def _sign_up(cur: psycopg.Cursor[Any], google_sub: str, email: str, now: datetime, limit: int,
                 per_day: int | None) -> Sequence[Any] | None:
        """Add this Google account as a user, unless its address is taken; SignUpFull or SignUpsToday at a limit."""
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('astraea:users:sign-up'))")  # one sign-up at a time
        cur.execute("SELECT 1 FROM users WHERE email_key = %s", (email_key(email),))
        if cur.fetchone() is not None:  # the address belongs to another Google account
            return None
        cur.execute("SELECT count(*) FROM users")
        count = cur.fetchone()
        if count is not None and count[0] >= limit:
            raise SignUpFull(f"The list has {count[0]} accounts (AUTH_MAX_USERS {limit})")
        if per_day is not None:
            cur.execute("SELECT count(*) FROM users WHERE signed_up_at > %s", (now - timedelta(days=1),))
            today = cur.fetchone()
            if today is not None and today[0] >= per_day:
                raise SignUpsToday(f"{today[0]} accounts signed up in the last 24 hours "
                                   f"(AUTH_MAX_SIGNUPS_PER_DAY {per_day})")
        cur.execute(f"INSERT INTO users (email, google_sub, role, signed_up_at) VALUES (%s, %s, 'user', %s) "
                    f"ON CONFLICT (email_key) DO NOTHING RETURNING {_COLUMNS}", (email, google_sub, now))
        return cur.fetchone()

    # ----------------------------------------------------------- the admin page

    def add(self, email: str, role: Role) -> User:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(f"INSERT INTO users (email, role) VALUES (%s, %s) ON CONFLICT (email_key) DO NOTHING "
                            f"RETURNING {_COLUMNS}", (email, role))
                row = cur.fetchone()
        except psycopg.Error as exc:
            raise _storage_error("Adding a user", exc) from exc
        if row is None:
            raise UserExists(f"{email} is already on the list")
        return _user(row)

    def _protected(self, user: User, acting: str | None) -> str | None:
        if self._is_first_admin(user.email):
            return "The first admin (AUTH_ADMIN_EMAIL) always stays an active admin."
        if user.id == acting:
            return "You can't remove your own admin access; ask another admin."
        return None

    def update(self, user_id: str, *, role: Role | None, active: bool | None, acting: str | None) -> User:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                key = _uuid(user_id)
                cur.execute(f"SELECT {_COLUMNS} FROM users WHERE id = %s FOR UPDATE", (key,))
                row = cur.fetchone() if key is not None else None
                if row is None:
                    raise NotFound("No such user")
                user = _user(row)
                demoted = (role is not None and role != "admin") or active is False
                reason = self._protected(user, acting) if demoted else None
                if reason:
                    raise ProtectedUser(reason)
                cur.execute(f"UPDATE users SET role = COALESCE(%s, role), active = COALESCE(%s, active) "
                            f"WHERE id = %s RETURNING {_COLUMNS}", (role, active, key))
                return _user(cur.fetchone() or row)
        except psycopg.Error as exc:
            raise _storage_error("Changing a user", exc) from exc

    def delete(self, user_id: str, *, acting: str | None) -> None:
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                key = _uuid(user_id)
                cur.execute(f"SELECT {_COLUMNS} FROM users WHERE id = %s FOR UPDATE", (key,))
                row = cur.fetchone() if key is not None else None
                if row is None:
                    raise NotFound("No such user")
                reason = self._protected(_user(row), acting)
                if reason:
                    raise ProtectedUser(reason.replace("remove your own admin access", "remove yourself"))
                cur.execute("DELETE FROM users WHERE id = %s", (key,))
                # Their agents' connections too (ADR 0016); their watchlist and proposals go by ON DELETE CASCADE.
                cur.execute("DELETE FROM mcp_oauth_grants WHERE data->>'subject' = %s", (str(key),))
        except psycopg.Error as exc:
            raise _storage_error("Removing a user", exc) from exc
