"""OAuth for the MCP endpoint (ADR 0013): how ChatGPT, claude.ai and other remote agents connect.

The MCP SDK implements the protocol (discovery documents, Dynamic Client Registration, /authorize, /token with
PKCE, /revoke, and the 401 that points agents to all of it); this module is the part only ASTRAEA can supply:

* **Who may approve an agent**: any user, signed in to the dashboard with Google (ADR 0014, 0016), for their own
  watchlist. ``/authorize`` sends the browser to ``/oauth/consent`` (in the API, behind the sign-in); the user sees
  which agent asks and allows or denies. They see and disconnect their agents on the Agents page.
* **Storage** (``mcp_oauth_clients``, ``mcp_oauth_grants``): registered agents, one-time codes (5 minutes) and
  refresh tokens (30 days, rotated on use), the codes and tokens only as SHA-256 hashes.
* **Access tokens**: signed (HMAC-SHA256 with a key derived from ``AUTH_SESSION_SECRET``) and not stored,
  valid one hour, and only while the user's connection of that agent stands (a live refresh token): disconnecting
  ends them at once. Rotating the session secret invalidates every access token at once.
* **The static token** of ADR 0010 (``MCP_TOKEN_SHA256``) keeps working next to OAuth, for local clients.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from urllib.parse import urlencode

import anyio
import psycopg
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

ConnectionFactory = Callable[[], AbstractContextManager[psycopg.Connection]]

SCOPE: Final = "mcp"
ACCESS_TTL_S: Final = 3600
REFRESH_TTL_S: Final = 30 * 24 * 3600
CODE_TTL_S: Final = 300
CONSENT_TTL_S: Final = 600
MAX_CLIENTS: Final = 100            # registration is open by design; this bounds what it can fill
ABANDONED_CLIENT_S: Final = 24 * 3600  # a registration never approved within a day is removed
CONSENT_PATH: Final = "/oauth/consent"
STATIC_CLIENT: Final = "static-token"
#: Every path the SDK serves for OAuth; the API routes them to the MCP app and keeps them out of the login.
OAUTH_PATHS: Final = ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp",
                      "/authorize", "/token", "/register", "/revoke")

logger = logging.getLogger(__name__)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Signer:
    """Signs small JSON payloads with a key of their own, derived from the session secret per purpose."""

    def __init__(self, session_secret: str, purpose: str) -> None:
        self._key = hmac.new(session_secret.encode(), f"astraea-mcp-oauth:{purpose}".encode(), hashlib.sha256).digest()

    def sign(self, payload: dict[str, Any]) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        return f"{body}.{_b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())}"

    def read(self, token: str, now: float) -> dict[str, Any] | None:
        """The payload, or None if the signature is wrong, it can't be read, or it has expired (``exp``)."""
        body, _, signature = token.rpartition(".")
        if not body or not hmac.compare_digest(signature, _b64(hmac.new(self._key, body.encode(),
                                                                          hashlib.sha256).digest())):
            return None
        try:
            payload = json.loads(_unb64(body))
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict) or float(payload.get("exp", 0)) <= now:
            return None
        return payload


# --------------------------------------------------------------------------- storage


@dataclass(frozen=True)
class AgentConnection:
    """One agent connected for one user: what the Agents page and ``neo-mcp --agents`` show."""

    client_id: str
    name: str
    subject: str | None   # the user ID it acts for
    email: str | None     # that user's email, while they are on the list
    connected_at: datetime
    expires_at: datetime  # when its refresh token ends, unless it is used (and renewed) before


class OAuthStore:
    """Registered agents and the codes and refresh tokens issued to them (hashed). One connection per call."""

    def __init__(self, open_connection: ConnectionFactory) -> None:
        self._open = open_connection

    def client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._open() as conn:
            row = conn.execute("SELECT info FROM mcp_oauth_clients WHERE client_id = %s", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate(row[0]) if row else None

    def add_client(self, info: OAuthClientInformationFull, now: float) -> bool:
        """Register it, after removing registrations that were never approved; False if the limit is reached."""
        with self._open() as conn, conn.transaction():
            conn.execute("""DELETE FROM mcp_oauth_clients c WHERE c.created_at < to_timestamp(%s)
                            AND NOT EXISTS (SELECT 1 FROM mcp_oauth_grants g WHERE g.client_id = c.client_id)""",
                         (now - ABANDONED_CLIENT_S,))
            count = conn.execute("SELECT count(*) FROM mcp_oauth_clients").fetchone()
            if count is not None and count[0] >= MAX_CLIENTS:
                return False
            conn.execute("INSERT INTO mcp_oauth_clients (client_id, info) VALUES (%s, %s)",
                         (info.client_id, info.model_dump_json(exclude_none=True)))
        return True

    def clients(self) -> list[tuple[str, str, int]]:
        """``(client_id, name, live refresh tokens)`` of every registered agent, newest first."""
        with self._open() as conn:
            rows = conn.execute("""SELECT c.client_id, coalesce(c.info->>'client_name', ''),
                                          count(g.token_sha256) FILTER (WHERE g.kind = 'refresh'
                                                                        AND g.expires_at > now())
                                   FROM mcp_oauth_clients c LEFT JOIN mcp_oauth_grants g USING (client_id)
                                   GROUP BY c.client_id ORDER BY max(c.created_at) DESC""").fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def forget_client(self, client_id: str) -> bool:
        """Remove an agent and everything issued to it; its access tokens still work until they expire."""
        with self._open() as conn:
            return conn.execute("DELETE FROM mcp_oauth_clients WHERE client_id = %s", (client_id,)).rowcount > 0

    def put(self, kind: str, token: str, client_id: str, data: dict[str, Any], expires_at: float) -> None:
        with self._open() as conn:
            conn.execute("""INSERT INTO mcp_oauth_grants (token_sha256, kind, client_id, data, expires_at)
                            VALUES (%s, %s, %s, %s, to_timestamp(%s))""",
                         (_sha256(token), kind, client_id, json.dumps(data), expires_at))

    def get(self, kind: str, token: str, client_id: str, now: float) -> tuple[dict[str, Any], float] | None:
        """``(data, expires_at)`` of a live code or refresh token of this client."""
        with self._open() as conn:
            row = conn.execute("""SELECT data, extract(epoch FROM expires_at) FROM mcp_oauth_grants
                                  WHERE token_sha256 = %s AND kind = %s AND client_id = %s
                                    AND expires_at > to_timestamp(%s)""",
                               (_sha256(token), kind, client_id, now)).fetchone()
        return (row[0], float(row[1])) if row else None

    def take(self, kind: str, token: str, client_id: str, now: float) -> bool:
        """Delete it; True only for the one caller that did, so a code or refresh token works exactly once."""
        with self._open() as conn:
            return conn.execute("""DELETE FROM mcp_oauth_grants WHERE token_sha256 = %s AND kind = %s
                                   AND client_id = %s AND expires_at > to_timestamp(%s)""",
                                (_sha256(token), kind, client_id, now)).rowcount > 0

    # ----------------------------------------------------------- one user's agents (ADR 0016)

    def connections(self, subject: str | None = None) -> list[AgentConnection]:
        """Agents connected now (a live refresh token), for one user (``subject``) or, with None, for everyone."""
        with self._open() as conn:
            rows = conn.execute("""SELECT g.client_id, coalesce(c.info->>'client_name', ''), g.data->>'subject',
                                          u.email, min(g.created_at), max(g.expires_at)
                                   FROM mcp_oauth_grants g JOIN mcp_oauth_clients c USING (client_id)
                                   LEFT JOIN users u ON u.id::text = g.data->>'subject'
                                   WHERE g.kind = 'refresh' AND g.expires_at > now()
                                     AND (%(subject)s::text IS NULL OR g.data->>'subject' = %(subject)s::text)
                                   GROUP BY g.client_id, c.info, g.data->>'subject', u.email
                                   ORDER BY min(g.created_at) DESC""", {"subject": subject}).fetchall()
        return [AgentConnection(*r) for r in rows]

    def disconnect(self, client_id: str, subject: str) -> bool:
        """End this user's connection of this agent: its codes and refresh tokens, and with them its access tokens
        (:meth:`AstraeaOAuthProvider.load_access_token` checks). False if there was none."""
        with self._open() as conn:
            return conn.execute("DELETE FROM mcp_oauth_grants WHERE client_id = %s AND data->>'subject' = %s",
                                (client_id, subject)).rowcount > 0

    def connected(self, client_id: str, subject: str, now: float) -> bool:
        """Whether this user's connection of this agent still stands (a live refresh token)."""
        with self._open() as conn:
            row = conn.execute("""SELECT 1 FROM mcp_oauth_grants WHERE client_id = %s AND kind = 'refresh'
                                  AND data->>'subject' = %s AND expires_at > to_timestamp(%s) LIMIT 1""",
                               (client_id, subject, now)).fetchone()
        return row is not None

    def revoke_client_tokens(self, client_id: str) -> None:
        with self._open() as conn:
            conn.execute("DELETE FROM mcp_oauth_grants WHERE client_id = %s", (client_id,))


# --------------------------------------------------------------------------- the provider the SDK calls


@dataclass(frozen=True)
class PendingConsent:
    """An authorization request waiting for an admin, carried signed through the consent page."""

    client_id: str
    client_name: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    code_challenge: str
    state: str | None
    scopes: list[str]
    resource: str | None


class AstraeaOAuthProvider:
    """``OAuthAuthorizationServerProvider`` for the MCP SDK; see the module docstring."""

    def __init__(self, store: OAuthStore, *, public_url: str, session_secret: str, operator: str,
                 static_token_sha256: str | None = None, clock: Callable[[], float] = time.time) -> None:
        self.store, self.public_url, self.operator = store, public_url, operator
        self.resource = f"{public_url}/mcp"
        self._access, self._consent = Signer(session_secret, "access"), Signer(session_secret, "consent")
        self._static = static_token_sha256
        self._clock = clock

    def settings(self) -> AuthSettings:
        # Plain strings, parsed by the settings model itself: it keeps a path-less issuer without a trailing slash,
        # and clients compare the issuer exactly (RFC 8414).
        return AuthSettings.model_validate({
            "issuer_url": self.public_url, "resource_server_url": self.resource, "required_scopes": [SCOPE],
            "validate_token_resource": True, "service_documentation_url": f"{self.public_url}/api/docs",
            "client_registration_options": ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                                     default_scopes=[SCOPE]),
            "revocation_options": RevocationOptions(enabled=True)})

    # ----------------------------------------------------------- registration

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return await anyio.to_thread.run_sync(self.store.client, client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not await anyio.to_thread.run_sync(self.store.add_client, client_info, self._clock()):
            raise RegistrationError("invalid_client_metadata",
                                    "Too many agents are registered; an admin must remove some first.")
        logger.info("MCP agent registered: %s (%s)", client_info.client_name or "unnamed", client_info.client_id)

    # ----------------------------------------------------------- authorization: an admin decides

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pending = {"client_id": client.client_id or "", "client_name": client.client_name or "",
                   "redirect_uri": str(params.redirect_uri),
                   "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                   "code_challenge": params.code_challenge, "state": params.state,
                   "scopes": params.scopes or [SCOPE], "resource": params.resource,
                   "exp": self._clock() + CONSENT_TTL_S}
        return f"{self.public_url}{CONSENT_PATH}?{urlencode({'request': self._consent.sign(pending)})}"

    def pending(self, request: str) -> PendingConsent | None:
        """The request the consent page shows, or None if it was tampered with or is older than 10 minutes."""
        payload = self._consent.read(request, self._clock())
        if payload is None:
            return None
        payload.pop("exp", None)
        try:
            return PendingConsent(**payload)
        except TypeError:
            return None

    async def decide(self, pending: PendingConsent, allow: bool, subject: str) -> str:
        """Where to send the browser after the admin's answer: back to the agent with a code, or a refusal."""
        if not allow:
            logger.info("Admin denied MCP agent %s", pending.client_id)
            return construct_redirect_uri(pending.redirect_uri, error="access_denied",
                                          error_description="Access was denied.", state=pending.state)
        code = secrets.token_urlsafe(32)
        data = {"scopes": pending.scopes, "code_challenge": pending.code_challenge,
                "redirect_uri": pending.redirect_uri,
                "redirect_uri_provided_explicitly": pending.redirect_uri_provided_explicitly,
                "resource": pending.resource, "subject": subject}
        await anyio.to_thread.run_sync(self.store.put, "code", code, pending.client_id, data,
                                       self._clock() + CODE_TTL_S)
        logger.info("Admin %s allowed MCP agent %s (%s)", subject, pending.client_name or "unnamed",
                    pending.client_id)
        return construct_redirect_uri(pending.redirect_uri, code=code, state=pending.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        found = await anyio.to_thread.run_sync(self.store.get, "code", authorization_code, client.client_id or "",
                                               self._clock())
        if found is None:
            return None
        data, expires_at = found
        return AuthorizationCode(code=authorization_code, scopes=data["scopes"], expires_at=expires_at,
                                 client_id=client.client_id or "", code_challenge=data["code_challenge"],
                                 redirect_uri=AnyUrl(data["redirect_uri"]),
                                 redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
                                 resource=data.get("resource"), subject=data.get("subject"))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        client_id = client.client_id or ""
        if not await anyio.to_thread.run_sync(self.store.take, "code", authorization_code.code, client_id,
                                              self._clock()):
            raise TokenError("invalid_grant", "The authorization code was already used or has expired.")
        return await self._tokens(client_id, authorization_code.scopes, authorization_code.subject)

    # ----------------------------------------------------------- tokens

    async def _tokens(self, client_id: str, scopes: list[str], subject: str | None) -> OAuthToken:
        now = self._clock()
        access = "astraea_at_" + self._access.sign({"cid": client_id, "scp": scopes, "sub": subject,
                                                    "exp": int(now + ACCESS_TTL_S)})
        refresh = "astraea_rt_" + secrets.token_urlsafe(32)
        await anyio.to_thread.run_sync(self.store.put, "refresh", refresh, client_id,
                                       {"scopes": scopes, "subject": subject}, now + REFRESH_TTL_S)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL_S,
                          scope=" ".join(scopes), refresh_token=refresh)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        found = await anyio.to_thread.run_sync(self.store.get, "refresh", refresh_token, client.client_id or "",
                                               self._clock())
        if found is None:
            return None
        data, expires_at = found
        return RefreshToken(token=refresh_token, client_id=client.client_id or "", scopes=data["scopes"],
                            expires_at=int(expires_at), subject=data.get("subject"))

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        client_id = client.client_id or ""
        if not await anyio.to_thread.run_sync(self.store.take, "refresh", refresh_token.token, client_id,
                                              self._clock()):
            raise TokenError("invalid_grant", "The refresh token was already used or has expired.")
        return await self._tokens(client_id, scopes or refresh_token.scopes, refresh_token.subject)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self._static is not None and hmac.compare_digest(_sha256(token), self._static):
            return AccessToken(token=token, client_id=STATIC_CLIENT, scopes=[SCOPE], resource=self.resource,
                               subject=self.operator)
        if not token.startswith("astraea_at_"):
            return None
        payload = self._access.read(token.removeprefix("astraea_at_"), self._clock())
        if payload is None:
            return None
        subject = payload.get("sub")
        if subject is not None and not await anyio.to_thread.run_sync(
                self.store.connected, str(payload["cid"]), str(subject), self._clock()):
            return None  # the user disconnected it (or it was forgotten): its access tokens end at once
        return AccessToken(token=token, client_id=str(payload["cid"]), scopes=list(payload["scp"]),
                           expires_at=int(payload["exp"]), resource=self.resource, subject=payload.get("sub"))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Ends the agent's refresh tokens; an access token already issued lasts until it expires (an hour)."""
        await anyio.to_thread.run_sync(self.store.revoke_client_tokens, token.client_id)


# --------------------------------------------------------------------------- the consent page

CONSENT_HEADERS: Final = {  # never framed (a click can't be tricked out of an admin), never cached
    "X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
    # same-origin, not no-referrer: under no-referrer browsers send "Origin: null" with the page's own form, and the
    # answer's Origin check refuses it. Other sites (the agent's callback) still get no referrer.
    "Cache-Control": "no-store", "Referrer-Policy": "same-origin"}


def consent_html(pending: PendingConsent | None, *, request: str = "", operator: str = "", read_only: bool = False,
                 message: str = "") -> str:
    """The page where an admin allows or denies an agent; with ``pending`` None, just ``message``."""
    from html import escape
    from urllib.parse import urlsplit

    if pending is None:
        body = f'<p class="muted">{escape(message)}</p>'
    else:
        name = escape(pending.client_name or "An unnamed agent")
        target = escape(urlsplit(pending.redirect_uri).netloc or pending.redirect_uri)
        rights = ("read the catalog, passes, alerts and proposals" if read_only else
                  "read the catalog, passes, alerts and proposals, and act as you: watch objects, approve or "
                  "reject proposals, and run the analyst")
        body = f"""<p><b>{name}</b> asks to connect to ASTRAEA.</p>
      <p class="muted">It could {rights}, as <b>{escape(operator)}</b>, until you remove it.</p>
      <p class="muted">After your answer you return to <b>{target}</b>.</p>
      <form method="post" action="{CONSENT_PATH}">
        <input type="hidden" name="request" value="{escape(request)}">
        <button class="btn primary" type="submit" name="decision" value="allow">Allow</button>
        <button class="btn" type="submit" name="decision" value="deny">Deny</button>
      </form>"""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex">
  <title>ASTRAEA · Connect an agent</title>
  <link rel="stylesheet" href="/app.css">
</head>
<body class="login-page">
  <main class="login-wrap">
    <section class="panel login-card">
      <div class="brand"><span class="logo" aria-hidden="true"></span><b>ASTRAEA</b></div>
      <h1>Connect an agent</h1>
      {body}
    </section>
  </main>
</body>
</html>
"""
