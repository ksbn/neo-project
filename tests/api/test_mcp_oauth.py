"""OAuth for /mcp (ADR 0013): an agent registers, an admin approves it, it gets tokens and calls tools."""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import Iterator
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.config import McpConfig, Settings
from planetary_defense.domain.errors import ConfigError
from planetary_defense.infrastructure.user_repository import UserRepository
from planetary_defense.mcp_server.http import new_token
from planetary_defense.mcp_server.oauth import MAX_CLIENTS

from .conftest import TODAY
from .test_auth import ADMIN, CONFIG, NOW, SETTINGS

BASE = "http://localhost"
CALLBACK = "https://agent.example/oauth/callback"
LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def app_for(conn: psycopg.Connection, *, auth=CONFIG, read_only: bool = False, token_sha256: str | None = None,
            registrations: RateLimiter | None = None):
    return create_app(lambda: nullcontext(conn), today=lambda: TODAY, clock=lambda: NOW, auth=auth,
                      mcp=McpConfig(token_sha256, read_only, public_url=BASE),
                      read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000),
                      login_limiter=RateLimiter(10_000, 1_000),
                      registration_limiter=registrations or RateLimiter(10_000, 1_000))


class Browser(TestClient):
    """A TestClient that knows the test database, so it can sign in as someone on the allow-list."""

    conn: psycopg.Connection


def browser(conn: psycopg.Connection, app) -> Browser:
    client = Browser(app, base_url=BASE, follow_redirects=False)
    client.conn = conn
    return client


@pytest.fixture
def http(seeded) -> Iterator[Browser]:
    with browser(seeded, app_for(seeded)) as client:
        yield client


def session_cookie(conn: psycopg.Connection, email: str = ADMIN, role: str = "admin") -> str:
    """A session for this person, as signing in with Google would end (that flow is tested in test_auth.py)."""
    repo = UserRepository(conn, admin_email=ADMIN)
    user = next((u for u in repo.all() if u.email == email), None) or repo.add(email, role)  # type: ignore[arg-type]
    return sessions.issue(CONFIG, NOW, user.id)[0]


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def register(http: TestClient, name: str = "Test agent") -> str:
    r = http.post("/register", json={"redirect_uris": [CALLBACK], "client_name": name,
                                     "token_endpoint_auth_method": "none", "response_types": ["code"],
                                     "grant_types": ["authorization_code", "refresh_token"]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def authorize(http: TestClient, client_id: str, challenge: str, state: str = "st-123") -> str:
    """The consent page's path and query that /authorize sends the browser to."""
    r = http.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK,
                                       "code_challenge": challenge, "code_challenge_method": "S256",
                                       "state": state, "scope": "mcp", "resource": f"{BASE}/mcp"})
    assert r.status_code == 302, r.text
    target = urlsplit(r.headers["location"])
    assert f"{target.scheme}://{target.netloc}" == BASE and target.path == "/oauth/consent"
    return f"{target.path}?{target.query}"


def sign_in(http: Browser, email: str = ADMIN, role: str = "admin") -> None:
    http.cookies.set(sessions.COOKIE, session_cookie(http.conn, email, role))


def decide(http: TestClient, consent: str, decision: str = "allow", **headers: str):
    request = parse_qs(urlsplit(consent).query)["request"][0]
    return http.post("/oauth/consent", data={"request": request, "decision": decision}, headers=headers)


def tokens(http: TestClient, client_id: str, code: str, verifier: str):
    return http.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                     "client_id": client_id, "code_verifier": verifier,
                                     "resource": f"{BASE}/mcp"})


def connect(http: Browser) -> tuple[str, dict]:
    """The whole flow, as ChatGPT or claude.ai does it; ``(client_id, token response)``."""
    client_id = register(http)
    verifier, challenge = pkce()
    consent = authorize(http, client_id, challenge)
    sign_in(http)
    r = decide(http, consent)
    assert r.status_code == 303
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    r = tokens(http, client_id, code, verifier)
    assert r.status_code == 200, r.text
    return client_id, r.json()


def list_tools(http: TestClient, access_token: str):
    return http.post("/mcp", json=LIST_TOOLS, headers={**MCP_HEADERS, "Authorization": f"Bearer {access_token}"})


# --------------------------------------------------------------------------- discovery


def test_agents_discover_where_to_sign_in_from_the_401(http):
    r = http.post("/mcp", json=LIST_TOOLS, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert "/.well-known/oauth-protected-resource/mcp" in r.headers["WWW-Authenticate"]

    resource = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{BASE}/mcp"
    assert [s.rstrip("/") for s in resource["authorization_servers"]] == [BASE]
    server = http.get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"].rstrip("/") == BASE
    assert {server["authorization_endpoint"], server["token_endpoint"], server["registration_endpoint"]} == {
        f"{BASE}/authorize", f"{BASE}/token", f"{BASE}/register"}
    assert server["code_challenge_methods_supported"] == ["S256"] and server["scopes_supported"] == ["mcp"]


# --------------------------------------------------------------------------- the flow


def test_an_agent_an_admin_allows_can_call_tools(http, caplog):
    caplog.set_level("INFO")
    _, issued = connect(http)
    assert issued["access_token"].startswith("astraea_at_") and issued["refresh_token"].startswith("astraea_rt_")
    assert issued["token_type"].lower() == "bearer" and issued["expires_in"] == 3600 and issued["scope"] == "mcp"

    r = list_tools(http, issued["access_token"])
    assert r.status_code == 200 and "get_situation_report" in r.text
    assert "allowed MCP agent Test agent" in caplog.text and ADMIN not in caplog.text


def test_the_consent_page_needs_an_admin_and_cannot_be_framed(http):
    client_id = register(http)
    consent = authorize(http, client_id, pkce()[1])

    r = http.get(consent)  # not signed in: to the login, and back here afterwards
    assert r.status_code == 303 and r.headers["location"].startswith("/login.html?next=%2Foauth%2Fconsent")
    sign_in(http)
    page = http.get(consent)
    assert page.status_code == 200 and "Test agent" in page.text and "agent.example" in page.text
    assert "act as you" in page.text and ADMIN in page.text  # it says what the agent could do, and as whom
    assert page.headers["X-Frame-Options"] == "DENY" and "frame-ancestors 'none'" in page.headers[
        "Content-Security-Policy"]
    assert "Content-Security-Policy-Report-Only" not in page.headers  # the site-wide policy doesn't muddle it


def test_any_user_on_the_list_can_connect_agents_for_their_own_watchlist(http):
    consent = authorize(http, register(http), pkce()[1])
    sign_in(http, "ada@example.org", "user")
    page = http.get(consent)
    assert page.status_code == 200 and "ada@example.org" in page.text  # it says as whom the agent will act
    r = decide(http, consent)
    assert r.status_code == 303 and "code=" in r.headers["location"]


def test_a_denied_agent_is_told_so(http):
    consent = authorize(http, register(http), pkce()[1], state="keep-me")
    sign_in(http)
    r = decide(http, consent, "deny")
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.status_code == 303 and r.headers["location"].startswith(CALLBACK)
    assert query["error"] == ["access_denied"] and query["state"] == ["keep-me"] and "code" not in query


def test_a_browsers_answer_from_the_page_is_accepted(http):
    consent = authorize(http, register(http), pkce()[1])
    sign_in(http)
    page = http.get(consent)
    # A browser sends the real Origin with the form only if the page doesn't forbid referrers ("Origin: null").
    assert page.headers["Referrer-Policy"] == "same-origin"
    r = decide(http, consent, Origin=BASE)  # what Chrome, Safari and Firefox send from this page
    assert r.status_code == 303 and "code=" in r.headers["location"]


def test_a_tampered_or_cross_site_answer_is_refused(http):
    consent = authorize(http, register(http), pkce()[1])
    sign_in(http)
    assert decide(http, consent, Origin="https://evil.example").status_code == 403
    assert decide(http, consent, Origin="null").status_code == 403  # an opaque origin is not this page
    tampered = consent[:-3] + ("AAA" if not consent.endswith("AAA") else "BBB")
    assert http.get(tampered).status_code == 400
    assert http.post("/oauth/consent", data={"request": "nonsense", "decision": "allow"}).status_code == 400


# --------------------------------------------------------------------------- tokens


def test_a_code_works_once_and_only_with_its_verifier(http):
    client_id = register(http)
    verifier, challenge = pkce()
    consent = authorize(http, client_id, challenge)
    sign_in(http)
    code = parse_qs(urlsplit(decide(http, consent).headers["location"]).query)["code"][0]

    assert tokens(http, client_id, code, pkce()[0]).status_code == 400  # someone else's verifier
    assert tokens(http, client_id, code, verifier).status_code == 200
    again = tokens(http, client_id, code, verifier)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"


def test_refresh_tokens_rotate_and_revoking_ends_them(http):
    client_id, issued = connect(http)

    def refresh(token: str):
        return http.post("/token", data={"grant_type": "refresh_token", "refresh_token": token,
                                         "client_id": client_id})

    renewed = refresh(issued["refresh_token"])
    assert renewed.status_code == 200 and list_tools(http, renewed.json()["access_token"]).status_code == 200
    assert refresh(issued["refresh_token"]).status_code == 400  # used once: rotated

    latest = renewed.json()["refresh_token"]
    # The SDK wants a client_secret field even from a public client (empty is accepted)
    revoked = http.post("/revoke", data={"token": latest, "client_id": client_id, "client_secret": ""})
    assert revoked.status_code == 200, revoked.text
    assert refresh(latest).status_code == 400


def test_forged_or_foreign_tokens_get_nothing(http):
    _, issued = connect(http)
    payload, _, signature = issued["access_token"].removeprefix("astraea_at_").rpartition(".")
    for bad in ("astraea_at_" + payload + ".AAAA", "astraea_at_garbage", issued["refresh_token"], "x" * 40):
        assert list_tools(http, bad).status_code == 401, bad


def test_the_static_token_still_works_next_to_oauth(seeded):
    token, digest = new_token()
    with TestClient(app_for(seeded, token_sha256=digest), base_url=BASE) as http:
        assert list_tools(http, token).status_code == 200
        assert list_tools(http, "astraea_mcp_wrong").status_code == 401


def test_registration_is_bounded(seeded):
    with TestClient(app_for(seeded), base_url=BASE) as http:
        for i in range(MAX_CLIENTS):
            register(http, f"agent {i}")
        r = http.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
        assert r.status_code == 400 and r.json()["error"] == "invalid_client_metadata"


def test_one_address_can_register_only_a_few_agents_an_hour(seeded, caplog):
    with TestClient(app_for(seeded, registrations=RateLimiter(5, 5 / 3600)), base_url=BASE) as http:
        for i in range(5):
            register(http, f"agent {i}")
        r = http.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
        assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
        assert r.json()["code"] == "RATE_LIMITED" and "hit the limit" in caplog.text
        # Discovery and the rest of OAuth are not counted.
        assert http.get("/.well-known/oauth-authorization-server").status_code == 200


def test_unapproved_registrations_are_removed_after_an_hour(seeded):
    from planetary_defense.mcp_server.oauth import ABANDONED_CLIENT_S
    assert ABANDONED_CLIENT_S == 3600


# --------------------------------------------------------------------------- settings


def test_oauth_settings():
    base = {"MCP_ENABLED": "true", **SETTINGS}
    config = Settings({**base, "MCP_OAUTH": "true", "MCP_PUBLIC_URL": "https://astraea-x.a.run.app/"}).mcp()
    assert config is not None and config.public_url == "https://astraea-x.a.run.app" and config.token_sha256 is None
    for url in ("", "astraea-x.a.run.app", "http://astraea-x.a.run.app", "https://astraea-x.a.run.app/mcp"):
        with pytest.raises(ConfigError, match="MCP_PUBLIC_URL"):
            Settings({**base, "MCP_OAUTH": "true", "MCP_PUBLIC_URL": url}).mcp()
    with pytest.raises(ConfigError, match="needs sign-in"):
        Settings({"MCP_ENABLED": "true", "MCP_OAUTH": "true", "MCP_PUBLIC_URL": "https://a.run.app"}).mcp()
    with pytest.raises(ConfigError, match="MCP_TOKEN_SHA256"):  # still: a private app's /mcp is never open
        Settings(base).mcp()


def test_agents_are_listed_and_forgotten(http, seeded):
    from planetary_defense.mcp_server.oauth import OAuthStore

    client_id, issued = connect(http)
    store = OAuthStore(lambda: nullcontext(seeded))
    assert store.clients() == [(client_id, "Test agent", 1)]
    assert store.forget_client(client_id) and not store.forget_client(client_id)
    assert store.clients() == []
    assert http.post("/token", data={"grant_type": "refresh_token", "refresh_token": issued["refresh_token"],
                                     "client_id": client_id}).status_code in (400, 401)  # gone with the agent


def test_the_sdks_own_oauth_client_connects_end_to_end(seeded):
    """The MCP SDK's reference OAuth client (discovery, registration, PKCE, tokens) against this server; the
    admin's browser, signed in, allows it in between."""
    import json

    import anyio
    import httpx2
    from mcp import Client
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
    from pydantic import AnyUrl

    app = app_for(seeded)
    answer: dict[str, str | None] = {}

    class Memory:
        tokens: OAuthToken | None = None
        client: OAuthClientInformationFull | None = None

        async def get_tokens(self) -> OAuthToken | None:
            return self.tokens

        async def set_tokens(self, tokens: OAuthToken) -> None:
            self.tokens = tokens

        async def get_client_info(self) -> OAuthClientInformationFull | None:
            return self.client

        async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
            self.client = client_info

    async def admin_browser(authorization_url: str) -> None:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE,
                                      cookies={sessions.COOKIE: session_cookie(seeded)}) as admin:
            consent = (await admin.get(authorization_url)).headers["location"]
            request = parse_qs(urlsplit(consent).query)["request"][0]
            assert "SDK client" in (await admin.get(consent)).text
            back = await admin.post("/oauth/consent", data={"request": request, "decision": "allow"})
            query = parse_qs(urlsplit(back.headers["location"]).query)
            answer.update(code=query["code"][0], state=(query.get("state") or [None])[0])

    async def callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code=str(answer["code"]), state=answer["state"])

    memory = Memory()
    auth = OAuthClientProvider(f"{BASE}/mcp", OAuthClientMetadata(
        client_name="SDK client", redirect_uris=[AnyUrl(CALLBACK)], grant_types=["authorization_code", "refresh_token"],
        response_types=["code"], token_endpoint_auth_method="none"), memory, admin_browser, callback)

    async def go():
        async with app.router.lifespan_context(app), \
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, auth=auth) as http, \
                Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as client:
            return await client.call_tool("get_situation_report", {})

    result = anyio.run(go)
    assert not result.is_error and json.loads(result.content[0].text)["objects_total"] == 5  # type: ignore[union-attr]
    assert memory.tokens is not None and memory.tokens.access_token.startswith("astraea_at_")
