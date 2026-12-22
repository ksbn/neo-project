"""Settings: the one place that reads ``.env`` and the process environment.

Entry points call :meth:`Settings.load` once and pass the typed values on.
Adapters never read ``os.environ`` themselves.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import timedelta
from pathlib import Path
from typing import Final, Literal, Self

from dotenv import load_dotenv

from planetary_defense.domain.anomaly_rules import AlertThresholds
from planetary_defense.domain.errors import ConfigError

SSL_MODES: Final = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


@dataclass(frozen=True)
class DbConfig:
    """PostgreSQL connection settings."""

    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)  # keep the password out of logs/tracebacks
    sslmode: str = "prefer"  # hosted databases (Neon) need "require"

    @classmethod
    def from_mapping(cls, env: Mapping[str, str]) -> Self:
        """Build a config from ``DB_*`` variables.

        Raises:
            ConfigError: If a required variable is missing or DB_PORT is not an integer.
        """
        required = ("DB_NAME", "DB_USER", "DB_PASSWORD")
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ConfigError(f"Missing database settings in environment/.env: {', '.join(missing)}")

        port_raw = env.get("DB_PORT") or "5432"
        try:
            port = int(port_raw)
        except ValueError:
            raise ConfigError(f"DB_PORT must be an integer, got {port_raw!r}") from None

        sslmode = (env.get("DB_SSLMODE") or "prefer").strip()
        if sslmode not in SSL_MODES:
            raise ConfigError(f"DB_SSLMODE must be one of {', '.join(SSL_MODES)}, got {sslmode!r}")

        return cls(
            host=env.get("DB_HOST") or "localhost",
            port=port,
            dbname=env["DB_NAME"],
            user=env["DB_USER"],
            password=env["DB_PASSWORD"],
            sslmode=sslmode,
        )


LLM_PROVIDERS: Final = ("openrouter", "gemini", "groq", "ollama")


@dataclass(frozen=True)
class LlmConfig:
    """A free LLM provider for the Watchlist Analyst's reasons (ADR 0004)."""

    provider: Literal["openrouter", "gemini", "groq", "ollama"]
    model: str
    api_key: str | None = field(default=None, repr=False)  # never in logs or tracebacks; Ollama needs none
    base_url: str | None = None                            # Ollama only
    timeout_s: float = 30.0
    max_retries: int = 2                                   # retries after the first attempt


@dataclass(frozen=True)
class AuthConfig:
    """Sign-in with Google for a private deployment (ADR 0014): only accounts on the allow-list (the ``users``
    table) get in; ``admin_email`` is the first admin, who needs no invitation. With ``open_signup`` (ADR 0017)
    any Google account gets in and is added as a user at its first sign-in, while the list has fewer than
    ``max_users`` accounts and fewer than ``max_signups_per_day`` signed up in the last 24 hours."""

    session_secret: str = field(repr=False)  # signs the session cookies; rotating it signs everyone out
    google_client_id: str
    google_client_secret: str = field(repr=False)
    admin_email: str
    public_url: str                          # where Google sends the browser back: {public_url}/api/v1/auth/...
    session_hours: float = 12.0
    cookie_secure: bool = True               # false only for local http testing
    analyses_per_hour: int = 3               # analyst runs per user (each can spend the LLM quota); admins: no limit
    open_signup: bool = False                # anyone with a Google account may sign up (ADR 0017)
    max_users: int = 25                      # with open_signup: no new accounts once the list has this many
    max_signups_per_day: int = 5             # with open_signup: at most this many sign-ups in any 24 hours


def _public_url(raw: str) -> str | None:
    """An https origin without a path, or http on localhost; None if it is neither."""
    url = raw.strip().rstrip("/")
    if re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?", url) or re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d+)?",
                                                                          url):
        return url
    return None


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


@dataclass(frozen=True)
class McpConfig:
    """The MCP endpoint (ADR 0010). ``token_sha256`` None: no static token. ``public_url`` set: agents may also
    connect with OAuth (ADR 0013), approved by the operator; it is the app's public https address."""

    token_sha256: str | None = field(default=None, repr=False)
    read_only: bool = False
    public_url: str | None = None


@dataclass(frozen=True)
class TelemetryConfig:
    """Where traces, metrics and logs go (ADR 0009); only built when TELEMETRY_ENABLED is true."""

    otlp_endpoint: str = "http://localhost:4318"  # OTLP/HTTP base; /v1/traces, /v1/metrics, /v1/logs are appended
    environment: str = "local"
    metric_interval_s: float = 10.0
    # e.g. {"Authorization": "Basic ..."} for Grafana Cloud; a credential, so never in logs or reprs
    headers: dict[str, str] = field(default_factory=dict, repr=False)


def parse_otlp_headers(raw: str) -> dict[str, str]:
    """``key=value,key2=value2`` as in OTEL_EXPORTER_OTLP_HEADERS; values may be URL-encoded (``Basic%20...``).

    Raises:
        ConfigError: An entry without ``=`` or with an empty name.
    """
    from urllib.parse import unquote

    headers: dict[str, str] = {}
    for entry in filter(None, (part.strip() for part in raw.split(","))):
        name, sep, value = entry.partition("=")
        if not sep or not name.strip():
            raise ConfigError("TELEMETRY_OTLP_HEADERS must look like 'Authorization=Basic <base64>' "
                              "(name=value, comma-separated)")
        headers[unquote(name.strip())] = unquote(value.strip())
    return headers


@dataclass(frozen=True)
class Settings:
    """A snapshot of the environment, validated per use.

    Each accessor validates only what it needs, so a ``--dry-run`` works without
    database settings and the dashboard can show a missing NASA key as a
    diagnostic instead of failing outright.
    """

    env: Mapping[str, str] = field(repr=False)

    @classmethod
    def load(cls) -> Self:
        """Read ``.env`` (without overriding real environment variables) and snapshot the environment."""
        load_dotenv()
        return cls(dict(os.environ))

    def db(self) -> DbConfig:
        return DbConfig.from_mapping(self.env)

    def nasa_api_key(self) -> str:
        """Raises ConfigError if ``NASA_API_KEY`` is unset (use ``DEMO_KEY`` explicitly for a trial)."""
        key = (self.env.get("NASA_API_KEY") or "").strip()
        if not key:
            raise ConfigError("NASA_API_KEY is not set; add it to .env (see .env.example; DEMO_KEY works for a trial)")
        return key

    def alert_thresholds(self) -> AlertThresholds:
        """Anomaly-rule thresholds; each field can be overridden with ALERT_<FIELD> (e.g. ALERT_WATCH_LD=12)."""
        overrides: dict[str, float] = {}
        for f in fields(AlertThresholds):
            name = f"ALERT_{f.name.upper()}"
            raw = (self.env.get(name) or "").strip()
            if raw:
                try:
                    overrides[f.name] = float(raw)
                except ValueError:
                    raise ConfigError(f"{name} must be a number, got {raw!r}") from None
        try:
            return AlertThresholds(**overrides)
        except ValueError as exc:
            raise ConfigError(f"Invalid alert thresholds: {exc}") from None

    def briefing_enabled(self) -> bool:
        """Whether the daily job writes a briefing after each run (BRIEFING_ENABLED, default false)."""
        return (self.env.get("BRIEFING_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}

    def auth(self) -> AuthConfig | None:
        """Sign-in with Google (ADR 0014), or None when it isn't configured (local development: the API is open).

        Raises:
            ConfigError: AUTH_REQUIRED is true (as in the deployed image) but sign-in isn't configured, or a setting
                is invalid.
        """
        env = {k: (v or "").strip() for k, v in self.env.items()}
        client_id = env.get("AUTH_GOOGLE_CLIENT_ID", "")
        if not client_id:
            if _flag(env, "AUTH_REQUIRED", False):
                raise ConfigError("AUTH_REQUIRED is true but AUTH_GOOGLE_CLIENT_ID is not set: create a Google "
                                  "OAuth client (docs/deploy.md, sign-in with Google)")
            return None
        if not client_id.endswith(".apps.googleusercontent.com"):
            raise ConfigError("AUTH_GOOGLE_CLIENT_ID must be a Google OAuth client ID "
                              "(...apps.googleusercontent.com)")
        client_secret = env.get("AUTH_GOOGLE_CLIENT_SECRET", "")
        if not client_secret:
            raise ConfigError("AUTH_GOOGLE_CLIENT_SECRET is not set (the Google OAuth client's secret)")
        from planetary_defense.domain.users import normalize_email

        admin_email = normalize_email(env.get("AUTH_ADMIN_EMAIL", ""))
        if admin_email is None:
            raise ConfigError("AUTH_ADMIN_EMAIL must be the first admin's Google email address")
        public_url = _public_url(env.get("AUTH_PUBLIC_URL", ""))
        if public_url is None:
            raise ConfigError("AUTH_PUBLIC_URL must be the app's address, e.g. https://astraea-....run.app "
                              "(no path; http only for localhost)")
        secret = env.get("AUTH_SESSION_SECRET", "")
        if len(secret) < 32:
            raise ConfigError("AUTH_SESSION_SECRET must be at least 32 characters (`neo-api --new-session-secret` "
                              "prints one)")
        try:
            hours = float(env.get("AUTH_SESSION_HOURS") or 12)
        except ValueError:
            raise ConfigError("AUTH_SESSION_HOURS must be a number of hours") from None
        if not 0 < hours <= 24 * 30:
            raise ConfigError("AUTH_SESSION_HOURS must be between 0 and 720")
        try:
            analyses = int(env.get("AUTH_ANALYSES_PER_HOUR") or 3)
        except ValueError:
            raise ConfigError("AUTH_ANALYSES_PER_HOUR must be a whole number") from None
        if not 1 <= analyses <= 60:
            raise ConfigError("AUTH_ANALYSES_PER_HOUR must be between 1 and 60")
        try:
            max_users = int(env.get("AUTH_MAX_USERS") or 25)
        except ValueError:
            raise ConfigError("AUTH_MAX_USERS must be a whole number") from None
        if not 1 <= max_users <= 10_000:
            raise ConfigError("AUTH_MAX_USERS must be between 1 and 10000")
        try:
            per_day = int(env.get("AUTH_MAX_SIGNUPS_PER_DAY") or 5)
        except ValueError:
            raise ConfigError("AUTH_MAX_SIGNUPS_PER_DAY must be a whole number") from None
        if not 1 <= per_day <= 1_000:
            raise ConfigError("AUTH_MAX_SIGNUPS_PER_DAY must be between 1 and 1000")
        return AuthConfig(secret, client_id, client_secret, admin_email, public_url, hours,
                          _flag(env, "AUTH_COOKIE_SECURE", True), analyses,
                          _flag(env, "AUTH_OPEN_SIGNUP", False), max_users, per_day)

    def mcp(self) -> McpConfig | None:
        """The MCP endpoint at /mcp (ADR 0010), or None when MCP_ENABLED isn't true.

        Raises:
            ConfigError: the token digest is malformed, or the app has sign-in (AUTH_REQUIRED or a
                Google client ID) but no MCP_TOKEN_SHA256: a private app's MCP endpoint is never open.
        """
        env = {k: (v or "").strip() for k, v in self.env.items()}
        if not _flag(env, "MCP_ENABLED", False):
            return None
        digest = env.get("MCP_TOKEN_SHA256", "").lower() or None
        if digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ConfigError("MCP_TOKEN_SHA256 must be 64 hex characters (create it with `neo-mcp --new-token`)")
        private = _flag(env, "AUTH_REQUIRED", False) or bool(env.get("AUTH_GOOGLE_CLIENT_ID"))
        public_url = None
        if _flag(env, "MCP_OAUTH", False):
            public_url = _public_url(env.get("MCP_PUBLIC_URL", ""))
            if public_url is None:
                raise ConfigError("MCP_OAUTH needs MCP_PUBLIC_URL, the app's address, e.g. "
                                  "https://astraea-....run.app (no path)")
            if not env.get("AUTH_GOOGLE_CLIENT_ID"):
                raise ConfigError("MCP_OAUTH needs sign-in (AUTH_GOOGLE_CLIENT_ID): an admin approves each agent")
        if digest is None and public_url is None and private:
            raise ConfigError("MCP_ENABLED with sign-in needs MCP_TOKEN_SHA256 "
                              "(create it with `neo-mcp --new-token`) or MCP_OAUTH")
        return McpConfig(digest, _flag(env, "MCP_READ_ONLY", False), public_url)

    def forwarded_hops(self) -> int:
        """How many proxies in front of the app append to X-Forwarded-For (FORWARDED_HOPS): 1 behind Cloud Run,
        0 (the default) to use the TCP peer and ignore the header.

        Raises:
            ConfigError: not a whole number from 0 to 5.
        """
        raw = (self.env.get("FORWARDED_HOPS") or "0").strip()
        if not raw.isdigit() or not 0 <= int(raw) <= 5:
            raise ConfigError(f"FORWARDED_HOPS must be a whole number from 0 to 5, got {raw!r}")
        return int(raw)

    def telemetry(self) -> TelemetryConfig | None:
        """OpenTelemetry export (ADR 0009), or None when TELEMETRY_ENABLED isn't true (the default)."""
        env = {k: (v or "").strip() for k, v in self.env.items()}
        if not _flag(env, "TELEMETRY_ENABLED", False):
            return None
        endpoint = env.get("TELEMETRY_OTLP_ENDPOINT") or "http://localhost:4318"
        if not endpoint.startswith(("http://", "https://")):
            raise ConfigError(f"TELEMETRY_OTLP_ENDPOINT must start with http:// or https://, got {endpoint!r}")
        try:
            interval = float(env.get("TELEMETRY_METRIC_INTERVAL_S") or 10)
        except ValueError:
            raise ConfigError("TELEMETRY_METRIC_INTERVAL_S must be a number of seconds") from None
        if interval <= 0:
            raise ConfigError("TELEMETRY_METRIC_INTERVAL_S must be positive")
        headers = parse_otlp_headers(env.get("TELEMETRY_OTLP_HEADERS", ""))
        if headers and endpoint.startswith("http://") and not endpoint.startswith(("http://localhost", "http://127.0.0.1")):
            raise ConfigError("TELEMETRY_OTLP_HEADERS would be sent over plain http: use an https:// endpoint")
        return TelemetryConfig(endpoint.rstrip("/"), env.get("TELEMETRY_ENVIRONMENT") or "local", interval, headers)

    def log_format(self) -> Literal["json", "text"]:
        """How log lines look (LOG_FORMAT): ``json`` (one object per line, with a severity Cloud Logging reads),
        ``text`` (for people), or unset: ``json`` on Cloud Run (it sets K_SERVICE), ``text`` everywhere else."""
        raw = (self.env.get("LOG_FORMAT") or "").strip().lower()
        if raw in ("json", "text"):
            return "json" if raw == "json" else "text"
        if raw:
            raise ConfigError(f"LOG_FORMAT must be json or text, got {raw!r}")
        return "json" if (self.env.get("K_SERVICE") or "").strip() else "text"

    def analyst_enabled(self) -> bool:
        """Whether the daily job runs the Watchlist Analyst after each run (ANALYST_ENABLED, default false)."""
        return (self.env.get("ANALYST_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}

    def analyst_horizon_days(self) -> int:
        """How far ahead the scheduled analyst looks for passes (ANALYST_HORIZON_DAYS, 1-3653, default 365)."""
        raw = (self.env.get("ANALYST_HORIZON_DAYS") or "365").strip()
        try:
            days = int(raw)
        except ValueError:
            raise ConfigError(f"ANALYST_HORIZON_DAYS must be a whole number of days, got {raw!r}") from None
        if not 1 <= days <= 3653:
            raise ConfigError(f"ANALYST_HORIZON_DAYS must be between 1 and 3653, got {days}")
        return days

    def briefing_dir(self) -> Path:
        """Where briefings are written (BRIEFING_DIR, default ./briefings)."""
        return Path((self.env.get("BRIEFING_DIR") or "briefings").strip()).expanduser()

    def briefing_writer(self) -> str:
        """Who writes the briefing (BRIEFING_WRITER): rules (default, free), claude-code or api."""
        writer = (self.env.get("BRIEFING_WRITER") or "rules").strip().lower()
        if writer not in {"rules", "claude-code", "api"}:
            raise ConfigError(f"BRIEFING_WRITER must be rules, claude-code or api, got {writer!r}")
        return writer

    def briefing_claude_model(self) -> str | None:
        """Optional model for the claude-code writer (BRIEFING_CLAUDE_MODEL, e.g. sonnet); default: the plan's."""
        return (self.env.get("BRIEFING_CLAUDE_MODEL") or "").strip() or None

    def llm_config(self) -> LlmConfig | None:
        """The free LLM provider for the Watchlist Analyst, or None when none is configured.

        LLM_PROVIDER picks one (openrouter, gemini, groq, ollama, or none); without it, the first
        provider in that order with both a key and a model (Ollama: a model) is used.

        Raises:
            ConfigError: LLM_PROVIDER names a provider that isn't fully configured, or is unknown.
        """
        env = {k: (v or "").strip() for k, v in self.env.items()}
        chosen = env.get("LLM_PROVIDER", "").lower()
        if chosen == "none":
            return None
        if chosen and chosen not in LLM_PROVIDERS:
            raise ConfigError(f"LLM_PROVIDER must be one of {', '.join(LLM_PROVIDERS)} or none, got {chosen!r}")
        try:
            timeout = float(env.get("LLM_TIMEOUT_S") or 30)
        except ValueError:
            raise ConfigError(f"LLM_TIMEOUT_S must be a number of seconds, got {env.get('LLM_TIMEOUT_S')!r}") from None
        for provider in ([chosen] if chosen else LLM_PROVIDERS):
            prefix = provider.upper()
            model, key = env.get(f"{prefix}_MODEL"), env.get(f"{prefix}_API_KEY")
            if provider == "ollama":
                if model:
                    return LlmConfig("ollama", model, base_url=env.get("OLLAMA_BASE_URL") or None, timeout_s=timeout)
            elif model and key:
                return LlmConfig(provider, model, api_key=key, timeout_s=timeout)  # type: ignore[arg-type]
            if chosen:
                need = f"{prefix}_MODEL" if provider == "ollama" else f"{prefix}_API_KEY and {prefix}_MODEL"
                raise ConfigError(f"LLM_PROVIDER={provider} but {need} is not set")
        return None

    def orbit_cache_max_age(self) -> timedelta:
        """How long a cached orbit is used before asking NASA again (ORBIT_CACHE_MAX_AGE_DAYS, default 30)."""
        raw = (self.env.get("ORBIT_CACHE_MAX_AGE_DAYS") or "30").strip()
        try:
            days = int(raw)
        except ValueError:
            raise ConfigError(f"ORBIT_CACHE_MAX_AGE_DAYS must be a whole number, got {raw!r}") from None
        if days < 0:
            raise ConfigError(f"ORBIT_CACHE_MAX_AGE_DAYS must not be negative, got {days}")
        return timedelta(days=days)
