"""The MCP server over Streamable HTTP at ``/mcp``, inside the API (ADR 0010).

Stateless JSON mode (the 2026-07-28 protocol has no sessions): any Cloud Run instance can answer any request,
and responses are plain JSON, which the API's request-ID and telemetry middleware handle like any other.

Access is a bearer token: clients send ``Authorization: Bearer <token>``; the server keeps only its SHA-256
(``MCP_TOKEN_SHA256``). A random 256-bit token needs no slow hash, and the comparison is constant-time. Without
a token (local development without a login) the SDK's DNS-rebinding protection limits it to localhost.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any, Final

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

PATH: Final = "/mcp"
TOKEN_BYTES: Final = 32


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    """A fresh token and the digest to configure: ``(token, MCP_TOKEN_SHA256)``."""
    token = "astraea_mcp_" + secrets.token_urlsafe(TOKEN_BYTES)
    return token, token_digest(token)


class BearerTokenGate:
    """ASGI middleware: only requests carrying the configured token reach the MCP app."""

    def __init__(self, app: Any, token_sha256: str) -> None:
        self._app = app
        self._digest = token_sha256.lower().encode()

    def _allowed(self, scope: dict[str, Any]) -> bool:
        headers = dict(scope.get("headers") or [])
        scheme, _, token = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        return hmac.compare_digest(token_digest(token.strip()).encode(), self._digest)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or self._allowed(scope):
            await self._app(scope, receive, send)
            return
        body = json.dumps({"error": "unauthorized",
                           "message": "Send Authorization: Bearer <token> (the token from `neo-mcp --new-token`)."
                           }).encode()
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"www-authenticate", b'Bearer realm="astraea-mcp"')]})
        await send({"type": "http.response.body", "body": body})


def http_app(server: MCPServer, token_sha256: str | None, *, oauth: bool = False) -> Any:
    """The ASGI app serving ``server`` at :data:`PATH`; call ``server.session_manager.run()`` in the lifespan.

    ``oauth``: the server has an OAuth provider (ADR 0013), which then checks every token, the static one
    included, and also serves the OAuth endpoints; no :class:`BearerTokenGate` in front.
    """
    security = (TransportSecuritySettings(enable_dns_rebinding_protection=False) if token_sha256 or oauth
                else None)  # None: the SDK allows localhost hosts only
    app = server.streamable_http_app(streamable_http_path=PATH, stateless_http=True, json_response=True,
                                     transport_security=security)
    return BearerTokenGate(app, token_sha256) if token_sha256 and not oauth else app
