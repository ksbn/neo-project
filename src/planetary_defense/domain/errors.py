"""The typed error hierarchy shared by every module. Classification only.

Rule of thumb: the adapters in ``infrastructure/`` (``nasa_client.py``,
``nasa_dto.py``, ``repository.py``, ``db.py``) catch their library's exceptions
(``requests``, ``pydantic``, ``psycopg``) and re-raise one of the
:class:`NeoError` subclasses below, keeping the original as ``__cause__``.
Entry points catch only ``NeoError``; anything else is a bug and is allowed to
crash with a traceback.

How an error is *presented* is decided at each edge, not here:
``cli.CLI_OUTCOMES`` (exit code + log label) and ``api.errors.API_OUTCOMES``
(HTTP status + ErrorResponse code). Both resolve by walking the class's MRO, so a
new subclass is presented like its nearest mapped parent.
"""

from __future__ import annotations


class NeoError(Exception):
    """Base for expected, operational failures."""


class ConfigError(NeoError):
    """Missing or invalid settings. Fix the configuration; retrying will not help."""


class UpstreamError(NeoError):
    """The NASA NeoWs API could not be reached or returned an unusable response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class UpstreamUnavailable(UpstreamError):
    """Network failure, timeout or HTTP 5xx after all retries. Try again later."""


class UpstreamRateLimited(UpstreamError):
    """HTTP 429 after all retries. Try again later or use a personal API key."""


class UpstreamAuthError(UpstreamError):
    """HTTP 401/403: the API key is missing, invalid or revoked."""


class UpstreamRequestError(UpstreamError):
    """Another HTTP 4xx: NASA rejected our request. Retrying the same request won't help."""


class FeedContractError(UpstreamError):
    """NASA answered, but not in the documented format (schema drift, HTML error page)."""


class StorageError(NeoError):
    """PostgreSQL could not be reached, or a statement failed."""


class OrbitUnavailable(NeoError):
    """No usable orbit for an asteroid.

    NASA has none, it isn't elliptical, or NASA is unreachable and none is cached.
    """


class NotFound(NeoError):
    """The requested object is not stored."""


class UnknownObject(NeoError):
    """A write refers to an object that is not stored."""


class AlreadyWatched(NeoError):
    """The object is already on the watchlist (the watchlist's business key)."""


class IdempotencyKeyReused(NeoError):
    """An idempotency key was sent again with a different request body."""


class AccessRevoked(NeoError):
    """An agent acts for a user who was paused or removed, or who was never on the allow-list (ADR 0015)."""


class UserExists(NeoError):
    """An account with this email is already on the allow-list."""


class SignUpFull(NeoError):
    """Open sign-up (ADR 0017) is on, but the list already has AUTH_MAX_USERS accounts."""


class SignUpsToday(NeoError):
    """Open sign-up (ADR 0017) is on, but AUTH_MAX_SIGNUPS_PER_DAY accounts signed up in the last 24 hours."""


class ProtectedUser(NeoError):
    """The change would lock the admins out: the first admin (AUTH_ADMIN_EMAIL) and yourself stay active admins."""


class InvalidTransition(NeoError):
    """The requested change is not allowed from the current state (e.g. approving a rejected proposal)."""


class LlmUnavailable(NeoError):
    """A language-model provider could not produce a usable answer (not configured, rate-limited,
    timed out, or answered outside the schema). Callers fall back to deterministic text."""
