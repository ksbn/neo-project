"""The Watchlist Analyst's investigation agent over REST (ADR 0005).

The model is a scripted fake that speaks the ChatClient protocol: no network, no provider account,
no Claude. Every response is validated against openapi.yaml by :class:`ContractClient`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from planetary_defense.api.app import create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.application.ports import ChatTurn, ToolCall
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.domain.proposals import Provider

from .conftest import BARE, KF54, NEAR, TODAY, ZOOZVE
from contract import ContractClient

ANALYZE = "/watchlist-proposals/analyze"
LIST = "/watchlist-proposals"
APPROVE = "/watchlist-proposals/{proposal_id}/approve"
REJECT = "/watchlist-proposals/{proposal_id}/reject"
Calls = list[tuple[str, dict[str, Any]]]
Policy = Callable[[int, list[str], list[dict[str, Any]]], "Calls | str | Exception"]


def turn(calls: Calls | str, turn_no: int) -> ChatTurn:
    if isinstance(calls, str):
        return ChatTurn(calls, (), {"role": "assistant", "content": calls})
    tool_calls = tuple(ToolCall(f"t{turn_no}-{i}", name, json.dumps(args)) for i, (name, args) in enumerate(calls))
    return ChatTurn(None, tool_calls, {"role": "assistant", "content": "", "tool_calls": [
        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}} for c in tool_calls]})


class ScriptedChat:
    """Satisfies ChatClient. ``policy(turn, candidate_ids, messages)`` returns tool calls, text, or an error."""

    provider: Provider = "groq"
    model: str = "llama-3.3-70b-versatile"

    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.requests: list[list[dict[str, Any]]] = []

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatTurn:
        self.requests.append(list(messages))
        assert {t["function"]["name"] for t in tools} == {"get_object", "upcoming_passes", "decide"}
        ids = [c["neo_reference_id"] for c in json.loads(messages[1]["content"])["candidates"]]
        answer = self.policy(len(self.requests) - 1, ids, messages)
        if isinstance(answer, Exception):
            raise answer
        return turn(answer, len(self.requests))

    def tool_results(self) -> dict[str, Any]:
        """Every tool result the model received, by tool-call id."""
        last = self.requests[-1] if self.requests else []
        return {m["tool_call_id"]: json.loads(m["content"]) for m in last if m.get("role") == "tool"}


def item(ref: str, action: str = "propose", priority: str | None = "medium", threshold: float | None = None,
         **kw: Any) -> dict[str, Any]:
    return {"neo_reference_id": ref, "action": action, "priority": priority, "alert_threshold_ld": threshold,
            "reason": kw.get("reason", f"Object {ref} merits a closer look given its recent pass."),
            "evidence": kw.get("evidence", [f"object {ref} is on the shortlist"])}


def decide(*items: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return ("decide", {"decisions": list(items)})


def briefing(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return json.loads(messages[1]["content"])


def diligent(turn_no: int, ids: list[str], _messages: list[dict[str, Any]]) -> Calls | str:
    """Digs deeper into Zoozve's future, then decides all: high with a 2 LD alert for the closest pass."""
    if turn_no == 0:
        return [("upcoming_passes", {"neo_reference_id": ZOOZVE, "years": 20}),
                ("get_object", {"neo_reference_id": NEAR})]
    if turn_no == 1:
        return [decide(*[item(i, priority="high", threshold=2.0, reason="Passed 0.8 LD from Earth on 2026-11-20 at "
                              "25 km/s, inside the Moon's orbit.", evidence=["miss 0.8 LD", "no cached orbit"])
                         if i == NEAR else item(i) for i in ids])]
    return "All candidates decided."


def client_for(conn: psycopg.Connection, chat: ScriptedChat | None) -> ContractClient:
    app = create_app(lambda: nullcontext(conn), today=lambda: TODAY, llm=chat,
                     read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000))
    return ContractClient(TestClient(app, raise_server_exceptions=False))


def count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # type: ignore[arg-type]
    return row[0] if row else 0


def by_ref(body: dict) -> dict[str, dict]:
    return {p["neo_reference_id"]: p for p in body["proposals"]}


# --------------------------------------------------------------------------- the agent at work


def test_the_agent_is_briefed_digs_deeper_then_proposes_with_suggestions(seeded):
    chat = ScriptedChat(diligent)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert (body["source"], body["provider"], body["model"]) == ("agent", "groq", "llama-3.3-70b-versatile")
    assert (body["fallback_used"], body["fallback_reason"], body["agent_turns"]) == (False, None, 2)
    assert (body["created"], body["skipped"]) == (3, [])
    found = by_ref(body)
    near = found[NEAR]
    assert (near["source"], near["suggested_priority"], near["suggested_alert_threshold_ld"]) == ("agent", "high", 2.0)
    assert near["reason"] == "Passed 0.8 LD from Earth on 2026-11-20 at 25 km/s, inside the Moon's orbit."
    assert [(s["tool"], s["arguments"].get("by")) for s in near["trace"]] == [
        ("past_decisions", "briefing"), ("get_object", "briefing"), ("upcoming_passes", "briefing"),
        ("get_object", None), ("propose", None)]
    assert near["trace"][2]["result"] == "orbit not cached"
    assert near["trace"][-1]["arguments"]["evidence"] == ["miss 0.8 LD", "no cached orbit"]
    assert (found[ZOOZVE]["suggested_priority"], found[ZOOZVE]["suggested_alert_threshold_ld"]) == ("medium", None)
    assert count(seeded, "watchlist") == 0  # the agent only proposes


def test_the_briefing_and_tools_carry_real_catalog_data(seeded):
    chat = ScriptedChat(diligent)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    brief = briefing(chat.requests[0])
    assert [c["neo_reference_id"] for c in brief["candidates"]] == [NEAR, ZOOZVE, KF54]
    zoozve = brief["candidates"][1]
    obj = zoozve["object"]
    assert obj["potentially_hazardous"] is True and obj["orbit"] == {"class": "ATE", "moid_ld": 9.92}
    assert obj["diameter_m"] == {"min": 225, "max": 450}
    assert obj["recent_passes"][0] == {"date": "2026-11-02", "when": "about 20 days ago", "miss_ld": 15.65,
                                       "velocity_km_s": 8.7}
    assert obj["alerts"] and {"rule", "severity", "message", "date"} <= set(obj["alerts"][0])
    soon = {"date": "2034-10-31", "when": "in about 2900 days", "miss_ld": 16.8}
    assert zoozve["predicted"] == {"years": 10, "count": 1, "closest": soon, "passes": [soon]}
    assert zoozve["pass"]["triggers"] == ["hazardous_close_pass"]
    trace = by_ref(body)[ZOOZVE]["trace"]
    assert trace[1]["result"].startswith("225-450 m, PHA") and "MOID" in trace[1]["result"]
    assert trace[2]["result"] == "1 pass(es) in 10 y; closest 16.8 LD on 2034-10-31"
    assert trace[3]["result"] == "2 pass(es) in 20 y; closest 16.8 LD on 2034-10-31"  # the agent looked further
    assert chat.tool_results()["t1-0"]["count"] == 2


def skip_kf54(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
    if turn_no == 0:
        return [decide(item(NEAR, priority="critical", threshold=1.0), item(ZOOZVE),
                       item(KF54, "skip", None, reason="18.8 LD and no closer pass predicted."))]
    return "done"


def test_a_skip_is_stored_as_dismissed_and_reported(seeded):
    api = client_for(seeded, ScriptedChat(skip_kf54))
    body = api.post(ANALYZE, json={}).json()
    assert body["skipped"] == [{"neo_reference_id": KF54, "name": "(2001 KF54)",
                                "reason": "18.8 LD and no closer pass predicted."}]
    assert set(by_ref(body)) == {NEAR, ZOOZVE} and body["created"] == 2 and not body["fallback_used"]
    dismissed = api.get(LIST, params={"status": "dismissed"}).json()["items"]
    assert len(dismissed) == 1
    kf54 = dismissed[0]
    assert (kf54["neo_reference_id"], kf54["status"], kf54["source"], kf54["provider"]) == (
        KF54, "dismissed", "agent", "groq")
    assert kf54["reason"] == "18.8 LD and no closer pass predicted." and kf54["decided_at"] is not None
    assert (kf54["suggested_priority"], kf54["watchlist_entry_id"]) == (None, None)
    assert kf54["trace"][-1] == {"tool": "skip", "arguments": item(KF54, "skip", None,
                                 reason="18.8 LD and no closer pass predicted."),
                                 "result": "18.8 LD and no closer pass predicted."}
    assert count(seeded, "watchlist") == 0


def test_a_dismissed_pass_is_never_sent_to_the_agent_again(seeded):
    client_for(seeded, ScriptedChat(skip_kf54)).post(ANALYZE, json={})
    chat = ScriptedChat(diligent)
    again = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert (again["candidates"], again["created"], again["unchanged"], again["skipped"]) == (3, 0, 3, [])
    assert chat.requests == []  # nothing new: no tokens spent


def test_the_operator_can_overrule_a_dismissal(seeded):
    api = client_for(seeded, ScriptedChat(skip_kf54))
    api.post(ANALYZE, json={})
    kf54 = api.get(LIST, params={"status": "dismissed"}).json()["items"][0]
    r = api.post(APPROVE, path_params={"proposal_id": kf54["id"]}, json={"priority": "high"})
    assert r.status_code == 201 and r.json()["proposal_id"] == kf54["id"]
    approved = api.get(LIST, params={"status": "approved"}).json()["items"]
    assert [(p["neo_reference_id"], p["source"]) for p in approved] == [(KF54, "agent")]
    assert api.get(LIST, params={"status": "dismissed"}).json()["items"] == []


def test_a_dismissal_can_be_confirmed_by_rejecting_it(seeded):
    api = client_for(seeded, ScriptedChat(skip_kf54))
    api.post(ANALYZE, json={})
    kf54 = api.get(LIST, params={"status": "dismissed"}).json()["items"][0]
    r = api.post(REJECT, path_params={"proposal_id": kf54["id"]})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert count(seeded, "watchlist") == 0


def test_the_briefing_includes_the_operators_past_decisions(seeded):
    rules = client_for(seeded, None)
    near = rules.post(ANALYZE, json={"use_llm": False, "max_proposals": 1}).json()["proposals"][0]
    rules.post(REJECT, path_params={"proposal_id": near["id"]})
    chat = ScriptedChat(lambda t, ids, _m: [decide(*[item(i) for i in ids])] if t == 0 else "done")
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert [(d["name"], d["status"], d["triggers"]) for d in briefing(chat.requests[0])["operator_decisions"]] == [
        ("(2026 WN1)", "rejected", ["close_pass"])]
    assert by_ref(body)[ZOOZVE]["trace"][0]["result"] == "0 approved, 1 rejected"


# --------------------------------------------------------------------------- the code is the guard


def test_invalid_calls_and_decisions_get_errors_the_model_can_correct(seeded):
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return [("get_object", {"neo_reference_id": BARE}),                    # not on the shortlist
                    ("launch_probe", {}),                                          # no such tool
                    decide(item(NEAR, priority="urgent"),                          # not a priority
                           item(ZOOZVE, threshold=500),                            # out of range
                           item(KF54, priority=None),                              # proposing needs a priority
                           item(BARE))]                                            # can't add objects
        if turn_no == 1:
            return [decide(*[item(i) for i in ids])]
        return "done"

    chat = ScriptedChat(policy)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    results = [json.loads(m["content"]) for m in chat.requests[1] if m.get("role") == "tool"]
    assert "not on the shortlist" in results[0]["error"] and "unknown tool 'launch_probe'" in results[1]["error"]
    errors = {e["neo_reference_id"]: e["error"] for e in results[2]["errors"]}
    assert "priority" in errors[NEAR] and "alert_threshold_ld" in errors[ZOOZVE]
    assert errors[KF54] == "priority is required to propose" and "not on the shortlist" in errors[BARE]
    assert results[2]["accepted"] == [] and results[2]["still_undecided"] == [NEAR, ZOOZVE, KF54]
    assert set(by_ref(body)) == {NEAR, ZOOZVE, KF54} and BARE not in json.dumps(body["proposals"])
    near_trace = by_ref(body)[NEAR]["trace"]
    assert near_trace[-2]["result"].startswith("error: invalid decision: priority")  # the mistake is visible
    assert near_trace[-1]["result"] == "medium priority"


def test_one_decision_per_candidate(seeded):
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return [decide(item(NEAR, priority="low"))]
        return [decide(item(NEAR, priority="critical"), *[item(i) for i in ids if i != NEAR])] if turn_no == 1 \
            else "done"

    chat = ScriptedChat(policy)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert by_ref(body)[NEAR]["suggested_priority"] == "low"
    assert chat.requests and body["agent_turns"] == 2
    trace = by_ref(body)[NEAR]["trace"]
    assert trace[-1]["result"] == f"error: {NEAR} already has a decision"


def test_a_reply_without_decisions_is_nudged_to_decide(seeded):
    def policy(turn_no: int, ids: list[str], messages: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return "Let me think about these objects."
        assert messages[-1] == {"role": "user", "content": f"Call decide for: {NEAR}, {ZOOZVE}, {KF54}."}
        return [decide(*[item(i) for i in ids])]

    body = client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={}).json()
    assert body["agent_turns"] == 2 and {p["source"] for p in body["proposals"]} == {"agent"}


# --------------------------------------------------------------------------- bounded, with the rules as fallback


@pytest.mark.parametrize(("error", "reason"), [
    (LlmUnavailable("groq rate-limited"), "groq rate-limited"),
    (LlmUnavailable("groq timed out after 30 s"), "groq timed out after 30 s"),
    (LlmUnavailable("groq rejected the request (HTTP 400: tool_use_failed)"),
     "groq rejected the request (HTTP 400: tool_use_failed)"),
])
def test_when_the_provider_fails_at_once_the_rules_decide_everything(seeded, error, reason):
    body = client_for(seeded, ScriptedChat(lambda *_: error)).post(ANALYZE, json={}).json()
    assert (body["source"], body["provider"], body["agent_turns"]) == ("rules", None, 0)
    assert (body["fallback_used"], body["fallback_reason"], body["created"]) == (True, reason, 3)
    assert {(p["source"], p["suggested_priority"]) for p in body["proposals"]} == {("rules", None)}
    assert {len(p["trace"]) for p in body["proposals"]} == {0}


def test_a_failure_midway_keeps_the_agents_decisions_and_the_rules_finish(seeded):
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str | Exception:
        return [decide(item(NEAR, priority="high"))] if turn_no == 0 else LlmUnavailable("groq rate-limited")

    body = client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={}).json()
    assert body["source"] == "agent" and body["fallback_used"]
    assert body["fallback_reason"] == "groq rate-limited; the rules decided 2 candidate(s)"
    assert {i: p["source"] for i, p in by_ref(body).items()} == {NEAR: "agent", ZOOZVE: "rules", KF54: "rules"}


def test_the_turn_budget_is_enforced(seeded):
    chat = ScriptedChat(lambda _t, ids, _m: [("get_object", {"neo_reference_id": ids[0]})])  # never decides
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert len(chat.requests) == 6 and body["agent_turns"] == 6
    assert (body["source"], body["fallback_reason"]) == ("rules", "the agent used its 6 turns")
    assert body["created"] == 3


def test_the_tool_call_budget_is_enforced(seeded):
    chat = ScriptedChat(lambda _t, ids, _m: [("get_object", {"neo_reference_id": ids[0]})] * 41)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    assert len(chat.requests) == 1 and body["fallback_reason"] == "the agent used its 40 tool calls"
    assert {p["source"] for p in body["proposals"]} == {"rules"}


def test_use_llm_false_and_nothing_new_never_call_the_model(seeded):
    chat = ScriptedChat(diligent)
    api = client_for(seeded, chat)
    assert api.post(ANALYZE, json={"use_llm": False}).json()["agent_turns"] == 0
    again = api.post(ANALYZE, json={}).json()
    assert (again["created"], again["agent_turns"], again["fallback_used"]) == (0, 0, False)
    assert chat.requests == []


def test_without_a_provider_the_rules_decide_and_say_why(seeded):
    body = client_for(seeded, None).post(ANALYZE, json={}).json()
    assert (body["source"], body["fallback_reason"], body["agent_turns"]) == (
        "rules", "no LLM provider is configured", 0)


def test_listing_returns_the_agents_suggestions_and_trace(seeded):
    api = client_for(seeded, ScriptedChat(diligent))
    api.post(ANALYZE, json={})
    near = next(p for p in api.get(LIST).json()["items"] if p["neo_reference_id"] == NEAR)
    assert (near["source"], near["suggested_priority"], len(near["trace"])) == ("agent", "high", 5)


def test_the_trace_summarises_decisions_in_plain_words(seeded):
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return [decide(item(NEAR, priority="high", threshold=1.5), item(ZOOZVE),
                           item(KF54, "skip", None, reason="Distant pass, no closer one predicted."))]
        return "done"

    body = client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={}).json()
    assert by_ref(body)[NEAR]["trace"][-1]["result"] == "high priority, alert at 1.5 LD"
    assert by_ref(body)[ZOOZVE]["trace"][-1]["result"] == "medium priority"


def test_a_proposal_without_an_action_is_a_proposal(seeded):
    """Models often leave out "action" when proposing (seen live on Groq); skipping must be explicit."""
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            items = [{k: v for k, v in item(i, priority="high").items() if k != "action"} for i in ids]
            return [decide(*items)]
        return "done"

    body = client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={}).json()
    assert body["created"] == 3 and {p["suggested_priority"] for p in body["proposals"]} == {"high"}


def test_providers_get_a_lenient_schema_and_our_code_stays_strict():
    """Providers reject a whole reply that breaks the schema they were sent (HTTP 400 tool_use_failed); the
    limits are enforced per item by our validator instead, which the model can correct."""
    from planetary_defense.application.analyst_agent import TOOLS

    sent = json.dumps(TOOLS)
    for keyword in ("maxLength", "minLength", "maxItems", "minimum", "maximum", "exclusiveMinimum", "pattern"):
        assert f'"{keyword}"' not in sent, keyword
    decide_items = next(t for t in TOOLS if t["function"]["name"] == "decide")["function"]["parameters"][
        "properties"]["decisions"]["items"]
    assert decide_items["required"] == ["neo_reference_id"]
