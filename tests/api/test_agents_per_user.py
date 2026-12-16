"""Agents per user (ADR 0016): every user connects their own agents, sees only those, and can disconnect them;
a disconnected agent stops at once."""

from __future__ import annotations

from contextlib import nullcontext

from fastapi.testclient import TestClient

from planetary_defense.api import auth as sessions
from planetary_defense.api.app import create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.mcp_server.oauth import OAuthStore

from .conftest import TODAY
from .test_auth import ADMIN
from .test_mcp_oauth import BASE, app_for, browser, list_tools, session_cookie
from .test_watchlist_per_user import agent_token
from contract import ContractClient


def as_user(http, email: str, role: str = "user") -> ContractClient:
    """The same app, signed in as ``email`` (a session cookie as Google sign-in would set)."""
    http.cookies.clear()
    http.cookies.set(sessions.COOKIE, session_cookie(http.conn, email, role))
    return ContractClient(http)


def test_each_user_sees_and_disconnects_only_their_own_agents(seeded):
    with browser(seeded, app_for(seeded)) as http:
        adas = agent_token(http, "ada@example.org")
        admins = agent_token(http, ADMIN, "admin")

        ada = as_user(http, "ada@example.org")
        mine = ada.get("/agents").json()["items"]
        assert [a["name"] for a in mine] == ["agent of ada@example.org"]
        ada_agent = mine[0]["id"]
        admin_agent = as_user(http, ADMIN, "admin").get("/agents").json()["items"][0]["id"]

        ada = as_user(http, "ada@example.org")
        gone = ada.delete("/agents/{agent_id}", path_params={"agent_id": admin_agent})
        assert gone.status_code == 404  # someone else's agent: not Ada's to disconnect
        assert ada.delete("/agents/{agent_id}", path_params={"agent_id": ada_agent}).status_code == 204
        assert ada.get("/agents").json()["items"] == []
        http.cookies.clear()

        assert list_tools(http, adas).status_code == 401  # its access token stops at once, not in an hour
        assert list_tools(http, admins).status_code == 200  # the admin's agent is untouched


def test_a_disconnected_agent_cannot_renew_itself(seeded):
    from urllib.parse import parse_qs, urlsplit

    from .test_mcp_oauth import authorize, decide, pkce, register, tokens

    with browser(seeded, app_for(seeded)) as http:
        client_id = register(http)
        verifier, challenge = pkce()
        consent = authorize(http, client_id, challenge)
        as_user(http, "ada@example.org")
        code = parse_qs(urlsplit(decide(http, consent).headers["location"]).query)["code"][0]
        issued = tokens(http, client_id, code, verifier).json()
        ContractClient(http).delete("/agents/{agent_id}", path_params={"agent_id": client_id})
        renew = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": issued["refresh_token"],
                                          "client_id": client_id})
        assert renew.status_code in (400, 401)


def test_removing_a_user_ends_their_agents(seeded):
    with browser(seeded, app_for(seeded)) as http:
        adas = agent_token(http, "ada@example.org")
        admin = as_user(http, ADMIN, "admin")
        ada_id = next(u["id"] for u in admin.get("/users").json()["items"] if u["email"] == "ada@example.org")
        assert admin.delete("/users/{user_id}", path_params={"user_id": ada_id}).status_code == 204
        http.cookies.clear()
        assert list_tools(http, adas).status_code == 401
        assert OAuthStore(lambda: nullcontext(seeded)).connections(ada_id) == []


def test_the_operators_list_shows_whom_each_agent_works_for(seeded):
    with browser(seeded, app_for(seeded)) as http:
        agent_token(http, "ada@example.org")
        agent_token(http, ADMIN, "admin")
    found = {(c.name, c.email) for c in OAuthStore(lambda: nullcontext(seeded)).connections()}
    assert found == {("agent of ada@example.org", "ada@example.org"), (f"agent of {ADMIN}", ADMIN)}


def test_without_sign_in_there_are_no_agents_to_list(seeded):
    app = create_app(lambda: nullcontext(seeded), today=lambda: TODAY, read_limiter=RateLimiter(10_000, 1_000),
                     write_limiter=RateLimiter(10_000, 1_000))
    with TestClient(app, base_url=BASE) as http:
        api = ContractClient(http)
        assert api.get("/agents").json() == {"items": []}
        assert api.delete("/agents/{agent_id}", path_params={"agent_id": "x"}).status_code == 404
