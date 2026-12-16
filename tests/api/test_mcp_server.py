"""The MCP server for LLM agents (ADR 0010): the real server through the SDK's in-memory client, on seeded data.

What an agent sees matters as much as what it can do, so these tests also pin the tool list, the annotations,
compact text, actionable errors, and that nothing from the database driver reaches the model.
"""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from typing import Any

import anyio
import psycopg
import pytest
from mcp import Client
from mcp.types import CallToolResult

from planetary_defense.domain.errors import StorageError
from planetary_defense.mcp_server.server import INSTRUCTIONS, Backend, build_server

from .conftest import BARE, FAST, KF54, NEAR, TODAY, ZOOZVE

READS = ["get_situation_report", "search_objects", "get_object", "list_upcoming_passes", "get_watchlist",
         "list_watchlist_proposals"]
WRITES = ["watch_object", "run_watchlist_analyst", "approve_proposal", "reject_proposal"]
NOW = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)


def server_for(conn: psycopg.Connection | None, **kw: Any):
    opener: Any = lambda: nullcontext(conn)  # noqa: E731 - None: tools that need no database
    return build_server(Backend(opener, today=lambda: TODAY, clock=lambda: NOW), **kw)


def call(server, tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
    async def go() -> CallToolResult:
        async with Client(server) as client:
            return await client.call_tool(tool, args or {})
    return anyio.run(go)


def ok(server, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """The text the model reads, parsed; also checks it agrees with structuredContent."""
    result = call(server, tool, args)
    assert not result.is_error, result.content[0].text  # type: ignore[union-attr]
    text = result.content[0].text  # type: ignore[union-attr]
    body = json.loads(text)
    assert result.structured_content is not None
    assert _drop_empty(result.structured_content) == body
    return body


def error(server, tool: str, args: dict[str, Any] | None = None) -> str:
    result = call(server, tool, args)
    assert result.is_error
    return result.content[0].text  # type: ignore[union-attr]


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_empty(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_empty(v) for v in value]
    return value


@pytest.fixture
def mcp(seeded):
    return server_for(seeded)


# --------------------------------------------------------------------------- what an agent sees on connecting


def listing(server) -> tuple[dict[str, Any], list[Any]]:
    async def go():
        async with Client(server) as client:
            return {t.name: t for t in (await client.list_tools()).tools}, (await client.list_prompts()).prompts
    return anyio.run(go)


def test_ten_tools_with_honest_annotations_and_two_prompts():
    tools, prompts = listing(server_for(None))
    assert list(tools) == READS + WRITES  # a deterministic order (clients cache it)
    for name in READS:
        assert tools[name].annotations.read_only_hint is True, name
    flags = {n: (tools[n].annotations.destructive_hint, tools[n].annotations.open_world_hint) for n in WRITES}
    assert flags == {"watch_object": (False, False), "run_watchlist_analyst": (False, True),
                     "approve_proposal": (True, False), "reject_proposal": (False, False)}
    assert all(t.output_schema and t.description and t.title for t in tools.values())
    assert [p.name for p in prompts] == ["daily_briefing", "review_proposals"]


def test_read_only_offers_no_write_tools():
    tools, _ = listing(server_for(None, allow_writes=False))
    assert list(tools) == READS


def test_what_the_model_reads_up_front_stays_small():
    tools, _ = listing(server_for(None))
    model_facing = sum(len(t.name) + len(t.description or "") + len(json.dumps(t.input_schema))
                       for t in tools.values())
    assert model_facing < 12_000, model_facing  # about 3k tokens for all ten tools
    assert len(INSTRUCTIONS) < 1_000 and INSTRUCTIONS.index("get_situation_report") < 200


# --------------------------------------------------------------------------- reading


def test_the_situation_report_answers_whats_going_on_in_one_call(mcp):
    report = ok(mcp, "get_situation_report")
    assert (report["today"], report["objects_total"], report["potentially_hazardous"]) == (TODAY.isoformat(), 5, 2)
    assert report["closest_latest_pass"]["neo_reference_id"] == NEAR
    assert report["pending_proposals"] == 0
    assert any("stale" in h for h in report["hints"])  # no pipeline run in the test data
    assert "cached" in report["upcoming_covers"]  # an empty list must not read as "nothing is coming"


def test_search_by_name_and_filters_with_names_next_to_ids(mcp):
    found = ok(mcp, "search_objects", {"name_contains": "zoozve"})
    assert [(i["name"], i["neo_reference_id"]) for i in found["items"]] == [("524522 Zoozve (2002 VE68)", ZOOZVE)]
    close = ok(mcp, "search_objects", {"max_miss_distance_ld": 1, "sort": "closest"})
    assert [i["neo_reference_id"] for i in close["items"]] == [NEAR]
    assert close["items"][0]["latest_pass"]["miss_distance_ld"] == pytest.approx(0.8, abs=0.01)


def test_concise_is_the_default_and_detailed_adds_fields(mcp):
    concise = ok(mcp, "search_objects", {"name_contains": "zoozve"})["items"][0]
    detailed = ok(mcp, "search_objects", {"name_contains": "zoozve", "response_format": "detailed"})["items"][0]
    assert "absolute_magnitude_h" not in concise and detailed["absolute_magnitude_h"] == 20.3
    text = call(mcp, "search_objects").content[0].text  # type: ignore[union-attr]
    assert "\n" not in text and ": " not in text and "null" not in text  # compact, no empty fields


def test_paging_says_how_to_continue(mcp):
    first = ok(mcp, "search_objects", {"limit": 2})
    assert (first["total"], first["returned"], first["next_offset"]) == (5, 2, 2)
    last = ok(mcp, "search_objects", {"limit": 2, "offset": 4})
    assert last["returned"] == 1 and "next_offset" not in last
    assert "Loosen a filter" in ok(mcp, "search_objects", {"name_contains": "nothing-like-this"})["hint"]


def test_get_object_by_name_or_id(mcp):
    by_name = ok(mcp, "get_object", {"object": "Zoozve"})
    by_id = ok(mcp, "get_object", {"object": ZOOZVE})
    assert by_name == by_id
    assert by_name["object"]["name"] == "524522 Zoozve (2002 VE68)"
    assert by_name["next_predicted_pass"]["date"] == "2034-10-31"  # from the cached orbit
    assert by_name["object"]["latest_pass"]["when"] == "about 20 days ago"  # NOW is 2026-11-22 09:00 UTC
    assert by_name["next_predicted_pass"]["when"] == "in about 2900 days"
    assert by_name["orbit"]["orbit_class"] == "ATE" and by_name["orbit"]["moid_ld"] == pytest.approx(9.93, abs=0.01)
    assert "semi_major_axis_au" not in by_name["orbit"]
    detailed = ok(mcp, "get_object", {"object": ZOOZVE, "response_format": "detailed"})
    assert detailed["orbit"]["semi_major_axis_au"] > 0 and detailed["nasa_jpl_url"]


def test_an_object_without_a_cached_orbit_says_so(mcp):
    near = ok(mcp, "get_object", {"object": NEAR})
    assert near["orbit"] == {"cached": False} and "next_predicted_pass" not in near
    assert "No orbit is cached" in near["hint"]


def test_an_ambiguous_name_lists_the_choices_and_an_unknown_one_says_what_to_try(mcp):
    message = error(mcp, "get_object", {"object": "2026"})
    assert "matches 3 objects" in message and f"(2026 WN1) = {NEAR}" in message and "neo_reference_id" in message
    assert "Try a shorter part of the name" in error(mcp, "get_object", {"object": "Apophis"})
    assert "has the ID" in error(mcp, "get_object", {"object": "123456"})


def test_upcoming_passes_are_scored_in_advance(mcp):
    ahead = ok(mcp, "list_upcoming_passes", {"within_days": 3653})
    assert [(i["neo_reference_id"], i["predicted_pass"]["date"]) for i in ahead["items"]] == [
        (ZOOZVE, "2034-10-31")]
    assert ahead["items"][0]["predicted_alert"]["severity"] in {"watch", "warning", "critical"}
    assert ok(mcp, "list_upcoming_passes")["total"] == 0  # nothing in the next 30 days


def test_invalid_arguments_are_rejected_with_the_reason(mcp):
    message = error(mcp, "search_objects", {"limit": 500})
    assert "limit" in message and "50" in message


def test_database_trouble_never_leaks_driver_text():
    @contextmanager
    def broken():
        raise StorageError("connection to server at 10.0.0.5 failed: password authentication failed")
        yield  # pragma: no cover

    server = build_server(Backend(broken, today=lambda: TODAY))
    message = error(server, "get_situation_report")
    assert "database is unavailable" in message and "10.0.0.5" not in message and "password" not in message


# --------------------------------------------------------------------------- writing


def test_watching_an_object_by_name_then_again_explains_what_to_do(mcp):
    watched = ok(mcp, "watch_object", {"object": "WN1", "priority": "high", "alert_threshold_ld": 1.5,
                                       "tags": ["close-pass"]})
    assert watched["outcome"] == "watched"
    assert (watched["entry"]["neo_reference_id"], watched["entry"]["priority"]) == (NEAR, "high")
    assert ok(mcp, "get_watchlist")["items"][0]["name"] == "(2026 WN1)"
    message = error(mcp, "watch_object", {"object": NEAR, "priority": "low"})
    assert "already on the watchlist" in message and "update proposal" in message


def test_the_analyst_proposes_and_the_operator_decides(mcp, seeded):
    run = ok(mcp, "run_watchlist_analyst", {"use_llm": False})
    assert run["decided_by"] == "rules" and run["created"] == len(run["proposals"]) == 3
    pending = ok(mcp, "list_watchlist_proposals")
    assert pending["total"] == 3
    ids = {p["neo_reference_id"]: p["proposal_id"] for p in pending["items"]}
    assert ok(mcp, "get_situation_report")["pending_proposals"] == 3

    approved = ok(mcp, "approve_proposal", {"proposal_id": ids[NEAR], "priority": "critical"})
    assert approved["outcome"] == "watched" and approved["entry"]["from_proposal"] is True
    again = ok(mcp, "approve_proposal", {"proposal_id": ids[NEAR]})  # safe to repeat
    assert again["entry"]["priority"] == "critical"
    assert ok(mcp, "reject_proposal", {"proposal_id": ids[KF54]})["proposal"]["status"] == "rejected"
    assert "list_watchlist_proposals" in error(mcp, "approve_proposal", {"proposal_id": ids[KF54]})

    rerun = ok(mcp, "run_watchlist_analyst", {"use_llm": False})
    assert rerun["created"] == 0 and "already decided" in rerun["hint"]
    row = seeded.execute("SELECT count(*) FROM watchlist").fetchone()
    assert row is not None and row[0] == 1


def test_detailed_proposals_carry_the_evidence(mcp):
    ok(mcp, "run_watchlist_analyst", {"use_llm": False})
    concise = ok(mcp, "list_watchlist_proposals")["items"][0]
    detailed = ok(mcp, "list_watchlist_proposals", {"response_format": "detailed"})["items"][0]
    assert "evidence" not in concise and "evidence" in detailed
    assert concise["reason"] and concise["triggers"] and concise["pass_kind"] in {"recorded", "predicted"}


# --------------------------------------------------------------------------- over HTTP, inside the API (/mcp)


def api_with_mcp(conn: psycopg.Connection, mcp_config, auth=None):
    from planetary_defense.api.app import create_app
    from planetary_defense.api.errors import RateLimiter

    return create_app(lambda: nullcontext(conn), today=lambda: TODAY, clock=lambda: NOW, auth=auth, mcp=mcp_config,
                      read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000))


def over_http(app, token: str | None, tool: str, base: str = "http://localhost") -> CallToolResult:
    """The SDK's own Streamable HTTP client against the app, in-process."""
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    async def go() -> CallToolResult:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with app.router.lifespan_context(app), \
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=base, headers=headers) as http, \
                Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
            return await client.call_tool(tool, {})
    return anyio.run(go)


def test_over_http_with_the_token(seeded):
    from planetary_defense.config import McpConfig
    from planetary_defense.mcp_server.http import new_token

    token, digest = new_token()
    app = api_with_mcp(seeded, McpConfig(digest))
    result = over_http(app, token, "get_situation_report", base="https://astraea.example.run.app")
    assert not result.is_error and json.loads(result.content[0].text)["objects_total"] == 5  # type: ignore[union-attr]


def test_without_the_right_token_nothing_is_answered(seeded):
    from fastapi.testclient import TestClient

    from planetary_defense.config import McpConfig
    from planetary_defense.mcp_server.http import new_token

    _, digest = new_token()
    with TestClient(api_with_mcp(seeded, McpConfig(digest))) as http:
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {digest}"}):
            r = http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers)
            assert r.status_code == 401 and r.headers["WWW-Authenticate"].startswith("Bearer")
            assert "neo-mcp --new-token" in r.json()["message"]


def test_the_token_replaces_sign_in_only_for_mcp_and_acts_for_the_first_admin(seeded):
    from fastapi.testclient import TestClient

    from planetary_defense.config import McpConfig
    from planetary_defense.infrastructure.user_repository import UserRepository
    from planetary_defense.mcp_server.http import new_token

    from .test_auth import ADMIN, CONFIG

    token, digest = new_token()
    refused = over_http(api_with_mcp(seeded, McpConfig(digest), auth=CONFIG), token, "get_watchlist")
    assert refused.is_error and "ACCESS_REVOKED" in refused.content[0].text  # type: ignore[union-attr]
    UserRepository(seeded, admin_email=ADMIN).add(ADMIN, "admin")  # it acts for the first admin (ADR 0015)
    assert not over_http(api_with_mcp(seeded, McpConfig(digest), auth=CONFIG), token, "get_watchlist").is_error
    with TestClient(api_with_mcp(seeded, McpConfig(digest), auth=CONFIG)) as http:  # no cookie: the API says no
        assert http.get("/api/v1/summary", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_read_only_over_http_has_no_write_tools(seeded):
    from planetary_defense.config import McpConfig
    from planetary_defense.mcp_server.http import new_token

    token, digest = new_token()
    result = over_http(api_with_mcp(seeded, McpConfig(digest, read_only=True)), token, "watch_object")
    assert result.is_error


def test_without_mcp_enabled_there_is_no_endpoint(seeded):
    from fastapi.testclient import TestClient

    with TestClient(api_with_mcp(seeded, None)) as http:
        assert http.post("/mcp", json={}).status_code in {404, 405}  # the static files, not an MCP server


def test_without_a_token_only_localhost_may_call(seeded):
    from planetary_defense.config import McpConfig

    app = api_with_mcp(seeded, McpConfig(None))
    assert not over_http(app, None, "get_watchlist", base="http://localhost:8010").is_error
    with pytest.raises(Exception):  # noqa: B017 - the SDK refuses the host (421) and the client raises
        over_http(app, None, "get_watchlist", base="https://evil.example.com")


# --------------------------------------------------------------------------- over stdio (neo-mcp)


def test_neo_mcp_speaks_mcp_on_stdout_and_logs_only_to_stderr(tmp_path):
    import os
    import shutil
    import sys

    from mcp import StdioServerParameters

    command = shutil.which("neo-mcp", path=os.path.dirname(sys.executable))
    if command is None:
        pytest.skip("neo-mcp is not installed in this environment")
    env = {"PATH": os.environ.get("PATH", ""), "DB_NAME": "x", "DB_USER": "x", "DB_PASSWORD": "x",
           "HOME": str(tmp_path)}  # listing tools needs no database

    async def go():
        params = StdioServerParameters(command=command, args=["--read-only"], env=env, cwd=str(tmp_path))
        async with Client(params) as client:
            return [t.name for t in (await client.list_tools()).tools]
    assert anyio.run(go) == READS


# --------------------------------------------------------------------------- the backend, divided by need


def test_each_tool_opens_only_what_it_needs(seeded, monkeypatch):
    """One connection per call, and the narrowest entry point: a search never builds the analyst."""
    opened: list[str] = []
    for name in ("catalog", "upcoming", "proposals", "analyst", "overview"):
        original = getattr(Backend, name)

        def recorded(self, _name=name, _original=original):
            opened.append(_name)
            return _original(self)
        monkeypatch.setattr(Backend, name, recorded)

    server = server_for(seeded)
    calls = [("get_situation_report", {}, "overview"), ("search_objects", {}, "catalog"),
             ("get_object", {"object": "Zoozve"}, "catalog"), ("get_watchlist", {}, "catalog"),
             ("list_upcoming_passes", {}, "upcoming"), ("list_watchlist_proposals", {}, "proposals"),
             ("run_watchlist_analyst", {"use_llm": False}, "analyst"),
             ("watch_object", {"object": ZOOZVE, "priority": "low"}, "catalog")]
    for tool, args, expected in calls:
        opened.clear()
        ok(server, tool, args)
        assert opened == [expected], tool


def test_an_id_is_checked_with_one_query_not_a_second_full_load(seeded, monkeypatch):
    """get_object by ID used to load the object twice (12 queries); now the ID check is a single query."""
    statements: list[str] = []
    original = psycopg.Cursor.execute

    def counting(self, query, *args, **kw):
        statements.append(str(query))
        return original(self, query, *args, **kw)
    monkeypatch.setattr(psycopg.Cursor, "execute", counting)

    server = server_for(seeded)
    ok(server, "get_object", {"object": ZOOZVE})  # warms the cached data_as_of (one query a minute)
    statements.clear()
    ok(server, "get_object", {"object": ZOOZVE})
    by_id = len(statements)
    statements.clear()
    ok(server, "get_object", {"object": "Zoozve"})  # a search (2 queries) plus the detail
    by_name = len(statements)
    assert by_id == by_name - 1  # by ID: one existence check plus the detail


# --------------------------------------------------------------------------- errors: one shape, a way forward


def error_body(server, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """The error object; the text the model reads and structuredContent are the same."""
    result = call(server, tool, args)
    assert result.is_error
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert result.structured_content == body
    return body["error"]


@pytest.mark.parametrize(("args", "field", "message", "fix"), [
    ({"limit": 500}, "limit", "limit must be at most 50 (got 500).", None),
    ({"passed_from": "next week"}, "passed_from", 'must be a date like 2026-12-05 (got "next week")',
     "passed_within_days"),
    ({"min_alert_level": "high"}, "min_alert_level", 'can\'t be "high"', 'Use "warning".'),  # a priority word
    ({"potentially_hazardous": "maybe"}, "potentially_hazardous", "must be true or false", None),
])
def test_invalid_arguments_are_one_plain_line_with_a_way_forward(args, field, message, fix):
    err = error_body(server_for(None), "search_objects", args)
    assert (err["code"], err["field"], err["retryable"]) == ("INVALID_ARGUMENTS", field, False)
    assert message in err["message"] and "pydantic" not in json.dumps(err) and "type=" not in err["message"]
    assert (fix in err["fix"]) if fix else ("fix" not in err)


def test_a_pattern_is_explained_not_shown_as_a_regular_expression():
    tags = error_body(server_for(None), "watch_object", {"object": "x", "priority": "low", "tags": ["Close Pass"]})
    assert 'lowercase words joined by dashes, at most 24 characters, e.g. "close-pass"' in tags["message"]
    assert "^[a-z0-9]" not in tags["message"]
    proposal = error_body(server_for(None), "reject_proposal", {"proposal_id": "abc"})
    assert "from list_watchlist_proposals" in proposal["message"]


def test_a_wrong_choice_lists_the_choices_and_suggests_the_closest():
    err = error_body(server_for(None), "watch_object", {"object": "x", "priority": "urgent"})
    assert err["choices"] == ["low", "medium", "high", "critical"] and err["fix"] == 'Use "critical".'


def test_an_unknown_tool_suggests_the_closest_one():
    err = error_body(server_for(None), "get_objects")
    assert err["code"] == "UNKNOWN_TOOL" and err["fix"] == 'Use "get_object".' and "search_objects" in err["choices"]


def test_domain_errors_use_the_rest_apis_codes(mcp):
    ok(mcp, "watch_object", {"object": NEAR, "priority": "low"})
    again = error_body(mcp, "watch_object", {"object": NEAR, "priority": "low"})
    assert (again["code"], again["retryable"]) == ("ALREADY_WATCHED", False) and "update proposal" in again["fix"]
    ambiguous = error_body(mcp, "get_object", {"object": "2026"})
    assert ambiguous["code"] == "AMBIGUOUS_OBJECT" and f"(2026 WN1) = {NEAR}" in ambiguous["choices"]
    assert error_body(mcp, "get_object", {"object": "Apophis"})["code"] == "NOT_FOUND"


def test_a_busy_database_is_retryable_with_a_delay():
    @contextmanager
    def busy():
        raise StorageError("connection refused")
        yield  # pragma: no cover

    err = error_body(build_server(Backend(busy, today=lambda: TODAY)), "get_watchlist")
    assert (err["code"], err["retryable"], err["retry_after_s"]) == ("STORAGE_UNAVAILABLE", True, 5)


def test_a_bug_gets_an_incident_id_that_is_also_in_the_log(caplog):
    @contextmanager
    def crash():
        raise RuntimeError("secret detail: /var/lib/postgres")
        yield  # pragma: no cover

    with caplog.at_level("ERROR"):
        err = error_body(build_server(Backend(crash, today=lambda: TODAY)), "get_watchlist")
    assert err["code"] == "INTERNAL_ERROR" and len(err["incident"]) == 8 and "secret" not in json.dumps(err)
    logged = [r for r in caplog.records if err["incident"] in r.getMessage()]
    assert logged and logged[0].exc_info is not None  # the traceback is on the server, under the incident ID


def test_every_call_is_counted_by_tool_and_outcome(mcp, monkeypatch):
    from planetary_defense.application import metrics

    counted: list[tuple[int, dict[str, str]]] = []
    monkeypatch.setattr(metrics.MCP_TOOL_CALLS, "add", lambda n, attrs: counted.append((n, attrs)))
    ok(mcp, "get_watchlist")
    error_body(mcp, "search_objects", {"limit": 500})
    error_body(mcp, "get_objects")
    assert [a for _, a in counted] == [{"tool": "get_watchlist", "outcome": "ok"},
                                       {"tool": "search_objects", "outcome": "INVALID_ARGUMENTS"},
                                       {"tool": "unknown", "outcome": "UNKNOWN_TOOL"}]


# --------------------------------------------------------------------------- inputs in plain words


def test_sort_takes_plain_words(mcp):
    def order(sort: str) -> list[str]:
        return [i["neo_reference_id"] for i in ok(mcp, "search_objects", {"sort": sort})["items"]]
    assert order("closest")[0] == NEAR and order("farthest")[0] == BARE  # 0.8 LD and 100 LD
    assert order("fastest")[0] == FAST and order("newest_pass")[0] == FAST  # 35 km/s, passed 2026-11-21
    assert order("largest")[0] == KF54  # 650 m
    err = error_body(mcp, "search_objects", {"sort": "distance"})  # the old code, as an agent might guess it
    assert err["fix"] == 'Use "closest".' and "newest_pass" in err["choices"]


def test_a_relative_window_instead_of_date_arithmetic(mcp):
    recent = ok(mcp, "search_objects", {"passed_within_days": 3})  # today is 2026-11-22: 19-22 November
    assert {i["neo_reference_id"] for i in recent["items"]} == {NEAR, FAST}
    both = error_body(mcp, "search_objects", {"passed_within_days": 3, "passed_from": "2026-11-01"})
    assert both["code"] == "INVALID_ARGUMENTS" and "not both" in both["message"]


# --------------------------------------------------------------------------- outputs: next steps, totals, freshness


def test_next_steps_are_ready_to_call_and_only_ever_reads(mcp):
    first = ok(mcp, "search_objects", {"potentially_hazardous": False, "sort": "closest", "limit": 2})
    step = first["next_steps"][0]
    assert step == {"tool": "search_objects", "why": "the next page",
                    "args": {"potentially_hazardous": False, "sort": "closest", "limit": 2, "offset": 2}}
    second = ok(mcp, step["tool"], step["args"])  # made exactly as suggested
    assert second["returned"] == 1 and "next_steps" not in second
    ok(mcp, "run_watchlist_analyst", {"use_llm": False})
    report = ok(mcp, "get_situation_report")
    tools = {s["tool"] for s in report["next_steps"]}
    assert "list_watchlist_proposals" in tools and tools <= set(READS)  # never a write tool
    assert {"tool": "get_object", "args": {"object": NEAR}, "why": "the closest recent pass: (2026 WN1)"} in \
        report["next_steps"]


def test_cut_lists_say_how_many_there_are(mcp):
    zoozve = ok(mcp, "get_object", {"object": ZOOZVE})
    assert zoozve["recent_passes_total"] >= len(zoozve["recent_passes"]) and "alerts_total" in zoozve


def test_object_answers_say_how_fresh_the_data_is(seeded):
    from datetime import date as d

    from planetary_defense.domain.models import IngestionRun, RunStatus
    from planetary_defense.infrastructure.repository import IngestionRunRepository

    IngestionRunRepository(seeded).record(IngestionRun(
        datetime(2026, 11, 22, 6, 0, tzinfo=UTC), datetime(2026, 11, 22, 6, 5, tzinfo=UTC), d(2026, 11, 19),
        d(2026, 11, 22), RunStatus.SUCCESS))
    server = server_for(seeded)
    for tool, args in (("search_objects", {}), ("get_object", {"object": ZOOZVE}), ("list_upcoming_passes", {})):
        assert ok(server, tool, args)["data_as_of"].startswith("2026-11-22T06:05"), tool


def test_replies_stay_within_a_size_budget(mcp):
    """Concise defaults keep each answer small; an item's size bounds a full page (10 by default)."""
    ok(mcp, "run_watchlist_analyst", {"use_llm": False})
    for tool, args, budget in (("get_situation_report", {}, 3_000), ("search_objects", {}, 4_000),
                               ("get_object", {"object": ZOOZVE}, 2_500), ("list_upcoming_passes",
                               {"within_days": 3653}, 2_000), ("get_watchlist", {}, 2_000),
                               ("list_watchlist_proposals", {}, 6_000)):
        text = call(mcp, tool, args).content[0].text  # type: ignore[union-attr]
        assert len(text) <= budget, (tool, len(text))
    items = ok(mcp, "search_objects", {"limit": 50})["items"]
    assert max(len(json.dumps(i, separators=(",", ":"))) for i in items) <= 360
