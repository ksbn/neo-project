"""What the app trusts from the network in front of it, and the security headers it sends back.

**The client's address.** Behind Cloud Run the TCP peer is Google's front end, and the client is in
``X-Forwarded-For``. Cloud Run keeps whatever list the client sent and appends the address it saw, so only the
rightmost ``hops`` entries were written by proxies we trust; everything to their left is whatever the client chose
to send. :class:`ForwardedFor` takes the entry ``hops`` from the right (``FORWARDED_HOPS``: 1 on Cloud Run, 0 =
use the TCP peer and ignore the header). Trusting the leftmost entry instead, as uvicorn does when every proxy is
trusted, let anyone pick their own address and so step around every per-client rate limit.

**Security headers.** :func:`security_headers` adds them to every response that doesn't set its own (the agent
consent page keeps its stricter ``DENY``). The full Content-Security-Policy is report-only until the 3D viewport
stops loading three.js from a CDN; the enforced policy is the part that can't break a page.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any, Final

Scope = MutableMapping[str, Any]

#: Sent on every response unless it already has the header.
SECURITY_HEADERS: Final[Mapping[str, str]] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",  # the dashboard frames its own /viewport.html
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    # Enforced now: nothing on the site needs plugins, a <base> elsewhere, or framing by other sites.
    "Content-Security-Policy": "frame-ancestors 'self'; base-uri 'self'; object-src 'none'",
    # Reported only (browser console), until three.js is served from this site.
    "Content-Security-Policy-Report-Only": (
        "default-src 'self'; script-src 'self' https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https://cdn.jsdelivr.net; media-src 'self'; connect-src 'self'; "
        "font-src 'self'; frame-src 'self'; frame-ancestors 'self'; base-uri 'self'; object-src 'none'; "
        "form-action 'self'"),
}
#: Only over https (browsers ignore it on http anyway). Six months, then raise it once nothing breaks.
HSTS: Final = "max-age=15552000; includeSubDomains"


def security_headers(headers: MutableMapping[str, str], *, https: bool) -> None:
    """Add the security headers a response doesn't already set."""
    has_csp = "content-security-policy" in {k.lower() for k in headers}
    for name, value in SECURITY_HEADERS.items():
        if name.startswith("Content-Security-Policy") and has_csp:
            continue  # the response chose its own policy (the consent page): don't weaken or muddle it
        if name not in headers:
            headers[name] = value
    if https and "Strict-Transport-Security" not in headers:
        headers["Strict-Transport-Security"] = HSTS


def forwarded_client(header: str, hops: int) -> str | None:
    """The address ``hops`` entries from the right of an X-Forwarded-For value; None if there are fewer."""
    entries = [e.strip() for e in header.split(",") if e.strip()]
    return entries[-hops] if hops > 0 and len(entries) >= hops else None


class ForwardedFor:
    """ASGI middleware: the client's address and scheme as the trusted proxies saw them (see the module doc).

    It rewrites the ASGI scope, so everything after it sees the same values: the rate limits, the access log and
    the traces. With ``hops`` 0 it does nothing.
    """

    def __init__(self, app: Any, hops: int) -> None:
        self.app, self.hops = app, hops

    async def __call__(self, scope: Scope, receive: Any, send: Any) -> None:
        if self.hops > 0 and scope["type"] in ("http", "websocket"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            client = forwarded_client(headers.get("x-forwarded-for", ""), self.hops)
            if client is not None:
                port = scope["client"][1] if scope.get("client") else 0
                scope["client"] = (client, port)
            proto = forwarded_client(headers.get("x-forwarded-proto", ""), self.hops)
            if proto in ("http", "https"):
                scope["scheme"] = proto if scope["type"] == "http" else ("wss" if proto == "https" else "ws")
        await self.app(scope, receive, send)
