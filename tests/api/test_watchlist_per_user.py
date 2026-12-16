"""A watchlist per user (ADR 0015): what one user watches, proposes and decides, no other user sees or changes,
in the REST API and through MCP agents. The objects themselves are shared."""

from __future__ import annotations

import json
from typing import Any

import pytest

from planetary_defense.api import auth as sessions
from planetary_defense.mcp_server.http import new_token

from .conftest import KF54, ZOOZVE
from .test_auth import ADMIN, Clock, FakeGoogle, add_user, client_for, private_app, sign_in, user_id
from .test_mcp_oauth import MCP_HEADERS, app_for, browser, session_cookie
from contract import ContractClient


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def team(seeded, clock, google) -> tuple[ContractClient, ContractClient, ContractClient]:
    """The first admin, Ada and Bob, each signed in in their own browser."""
    app = private_app(seeded, clock, google)
    admin, ada, bob = client_for(app), client_for(app), client_for(app)
    sign_in(admin, google)
    add_user(admin, "ada@example.org")
    add_user(admin, "bob@example.org")
    sign_in(ada, google, "ada@example.org")
    sign_in(bob, google, "bob@example.org")
    return admin, ada, bob


def watched(api: ContractClient) -> list[str]:
    return [e["neo_reference_id"] for e in api.get("/watchlist").json()["items"]]


def test_each_user_has_their_own_watchlist(team):
    admin, ada, bob = team
    assert ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}).status_code == 201
    assert watched(ada) == [ZOOZVE] and watched(bob) == [] and watched(admin) == []
    zoozve = {o["neo_reference_id"]: o for o in bob.get("/objects").json()["items"]}[ZOOZVE]
    assert zoozve["watched"] is False  # the shared catalog, Bob's flag
    assert bob.get("/objects", params={"watched": "true"}).json()["items"] == []
    assert ada.get("/summary").json()["watched_objects"] == 1 and bob.get("/summary").json()["watched_objects"] == 0
    assert bob.get("/objects/{neo_reference_id}", path_params={"neo_reference_id": ZOOZVE}).json()["watched"] is False

    # Bob may watch the same object: it is already on Ada's list, not on his.
    assert bob.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "low"}).status_code == 201
    again = ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"})
    assert again.status_code == 409 and again.json()["code"] == "ALREADY_WATCHED"  # still one per object per user


def test_idempotency_keys_are_per_user(team):
    _, ada, bob = team
    key = {"Idempotency-Key": "same-key-for-both"}
    first = ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}, headers=key)
    other = bob.post("/watchlist", json={"neo_reference_id": KF54, "priority": "low"}, headers=key)
    assert first.status_code == other.status_code == 201
    assert other.headers["Idempotent-Replayed"] == "false" and other.json()["neo_reference_id"] == KF54
    replay = ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}, headers=key)
    assert replay.headers["Idempotent-Replayed"] == "true" and replay.json()["id"] == first.json()["id"]


def test_proposals_belong_to_whoever_ran_the_analysis(team):
    _, ada, bob = team
    analysed = ada.post("/watchlist-proposals/analyze", json={"use_llm": False}).json()
    assert analysed["created"] >= 1
    mine = ada.get("/watchlist-proposals").json()
    assert mine["pagination"]["total"] == analysed["created"]
    assert bob.get("/watchlist-proposals").json()["pagination"]["total"] == 0
    proposal = mine["items"][0]["id"]
    for r in (bob.post("/watchlist-proposals/{proposal_id}/approve", path_params={"proposal_id": proposal}, json={}),
              bob.post("/watchlist-proposals/{proposal_id}/reject", path_params={"proposal_id": proposal})):
        assert r.status_code == 404  # someone else's proposal doesn't exist for Bob
    approved = ada.post("/watchlist-proposals/{proposal_id}/approve", path_params={"proposal_id": proposal}, json={})
    assert approved.status_code == 201 and watched(bob) == []
    assert approved.json()["neo_reference_id"] in watched(ada)

    # Bob's own analysis proposes the same objects for him: Ada's proposals and watchlist don't count for him.
    assert bob.post("/watchlist-proposals/analyze", json={"use_llm": False}).json()["created"] == analysed["created"]


def test_removing_a_user_removes_their_watchlist_and_proposals(team, seeded):
    admin, ada, _ = team
    ada.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"})
    ada.post("/watchlist-proposals/analyze", json={"use_llm": False})
    ada_id = user_id(admin, "ada@example.org")
    assert admin.delete("/users/{user_id}", path_params={"user_id": ada_id}).status_code == 204
    for table in ("watchlist", "watchlist_proposals"):
        row = seeded.execute(f"SELECT count(*) FROM {table} WHERE user_id = %s", (ada_id,)).fetchone()  # noqa: S608
        assert row == (0,), table


# --------------------------------------------------------------------------- agents act for their user


def call(http, tool: str, token: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """One tools/call over /mcp; the tool's JSON answer."""
    r = http.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                "params": {"name": tool, "arguments": arguments or {}}},
                  headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return json.loads(r.json()["result"]["content"][0]["text"])


def agent_token(http, email: str, role: str = "user") -> str:
    """An access token for an agent that ``email`` approved, signed in as them (the flow: test_mcp_oauth.py)."""
    from urllib.parse import parse_qs, urlsplit

    from .test_mcp_oauth import authorize, decide, pkce, register, tokens

    client_id = register(http, f"agent of {email}")
    verifier, challenge = pkce()
    consent = authorize(http, client_id, challenge)
    http.cookies.set(sessions.COOKIE, session_cookie(http.conn, email, role))
    answer = decide(http, consent)
    http.cookies.clear()
    code = parse_qs(urlsplit(answer.headers["location"]).query)["code"][0]
    return tokens(http, client_id, code, verifier).json()["access_token"]


def test_an_agent_works_on_the_watchlist_of_the_user_who_approved_it(seeded):
    with browser(seeded, app_for(seeded)) as http:
        admins = agent_token(http, ADMIN, "admin")
        adas = agent_token(http, "ada@example.org", "admin")  # PR 3: any user
        assert call(http, "watch_object", adas, {"object": ZOOZVE, "priority": "high"})["outcome"] == "watched"
        assert [e["neo_reference_id"] for e in call(http, "get_watchlist", adas)["items"]] == [ZOOZVE]
        assert call(http, "get_watchlist", admins)["items"] == []


def test_the_static_token_acts_for_the_first_admin(seeded):
    token, digest = new_token()
    with browser(seeded, app_for(seeded, token_sha256=digest)) as http:
        session_cookie(seeded)  # the first admin has signed in once
        assert call(http, "watch_object", token, {"object": KF54, "priority": "low"})["outcome"] == "watched"
        admin = seeded.execute("SELECT user_id::text FROM watchlist WHERE neo_reference_id = %s", (KF54,)).fetchone()
        assert admin is not None and admin[0] == seeded.execute(
            "SELECT id::text FROM users WHERE email = %s", (ADMIN,)).fetchone()[0]  # type: ignore[index]


def test_an_agent_stops_when_its_user_loses_access(seeded):
    with browser(seeded, app_for(seeded)) as http:
        adas = agent_token(http, "ada@example.org", "admin")  # PR 3: any user
        assert "items" in call(http, "get_watchlist", adas)
        seeded.execute("UPDATE users SET active = FALSE WHERE email = 'ada@example.org'")
        error = call(http, "get_watchlist", adas)["error"]
        assert error["code"] == "ACCESS_REVOKED" and not error["retryable"]
        seeded.execute("DELETE FROM users WHERE email = 'ada@example.org'")
        assert call(http, "get_watchlist", adas)["error"]["code"] == "ACCESS_REVOKED"
