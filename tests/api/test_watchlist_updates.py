"""Update proposals for watched objects (ADR 0008), over REST; every response checked against openapi.yaml."""

from __future__ import annotations

import json
from typing import Any

import psycopg
import pytest

from .conftest import KF54, NEAR, ZOOZVE
from .test_analyst_agent import Calls, ScriptedChat, client_for, decide, item

ANALYZE = "/watchlist-proposals/analyze"
LIST = "/watchlist-proposals"
APPROVE = "/watchlist-proposals/{proposal_id}/approve"
REJECT = "/watchlist-proposals/{proposal_id}/reject"
RULES_ONLY = {"use_llm": False}


def watch(api, ref: str, priority: str = "low", threshold: float | None = 2.0, note: str = "watched by hand") -> dict:
    r = api.post("/watchlist", json={"neo_reference_id": ref, "priority": priority, "alert_threshold_ld": threshold,
                                     "note": note, "tags": ["manual"]})
    assert r.status_code == 201
    return r.json()


def by_ref(body: dict) -> dict[str, dict]:
    return {p["neo_reference_id"]: p for p in body["proposals"]}


def entry_of(api, ref: str) -> dict:
    return next(e for e in api.get("/watchlist").json()["items"] if e["neo_reference_id"] == ref)


def count(conn: psycopg.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()  # type: ignore[arg-type]
    return row[0] if row else 0


# --------------------------------------------------------------------------- proposing


def test_a_watched_object_with_a_more_urgent_pass_gets_an_update_not_a_watch_proposal(api):
    watch(api, NEAR, "low", 2.0)  # NEAR passed 0.8 LD: inside the threshold, and critical by the rules
    body = api.post(ANALYZE, json=RULES_ONLY).json()
    near = by_ref(body)[NEAR]
    assert (near["kind"], near["status"], near["source"]) == ("update", "pending", "rules")
    assert near["current"] == {"priority": "low", "alert_threshold_ld": 2.0}
    assert (near["suggested_priority"], near["suggested_alert_threshold_ld"]) == ("critical", 2.0)
    assert near["metrics_snapshot"]["triggers"][:2] == ["inside_alert_threshold", "priority_escalation"]
    assert "Raise the watchlist priority from low to critical" in near["reason"]
    assert {p["kind"] for p in body["proposals"] if p["neo_reference_id"] != NEAR} == {"watch"}


def test_an_entry_that_already_fits_gets_no_update(api):
    watch(api, ZOOZVE, "medium", None)  # hazardous at 15.6 LD: medium by the rules
    body = api.post(ANALYZE, json=RULES_ONLY).json()
    assert ZOOZVE not in by_ref(body)


def test_re_running_never_duplicates_an_update(api, seeded):
    watch(api, NEAR)
    api.post(ANALYZE, json=RULES_ONLY)
    again = api.post(ANALYZE, json=RULES_ONLY).json()
    assert NEAR not in by_ref(again)
    assert count(seeded, f"SELECT count(*) FROM watchlist_proposals WHERE neo_reference_id = '{NEAR}'") == 1


def test_the_pass_that_led_to_watching_can_still_lead_to_an_update(api, seeded):
    first = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]
    assert first["kind"] == "watch"
    api.post(APPROVE, path_params={"proposal_id": first["id"]}, json={"priority": "low", "alert_threshold_ld": 2})
    update = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]
    assert update["kind"] == "update" and update["metrics_snapshot"]["approach_date"] == \
        first["metrics_snapshot"]["approach_date"]


# --------------------------------------------------------------------------- applying


def test_approving_an_update_changes_the_existing_entry(api, seeded):
    manual = watch(api, NEAR, "low", 2.0)
    near = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]
    r = api.post(APPROVE, path_params={"proposal_id": near["id"]})
    assert r.status_code == 200 and "Location" not in r.headers
    entry = r.json()
    assert entry["id"] == manual["id"]  # the same entry, changed; nothing added
    assert (entry["priority"], entry["alert_threshold_ld"]) == ("critical", 2.0)
    assert (entry["note"], entry["tags"]) == ("watched by hand", ["manual"])  # kept: not given
    assert count(seeded, "SELECT count(*) FROM watchlist") == 1
    proposal = next(p for p in api.get(LIST, params={"status": "approved"}).json()["items"]
                    if p["neo_reference_id"] == NEAR)
    assert proposal["kind"] == "update" and proposal["watchlist_entry_id"] == manual["id"]


def test_the_operator_can_choose_other_values_when_applying(api):
    watch(api, NEAR, "low", 2.0)
    near = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]
    body = {"priority": "high", "alert_threshold_ld": 1.5, "note": "Raised after the 0.8 LD pass.", "tags": ["close"]}
    entry = api.post(APPROVE, path_params={"proposal_id": near["id"]}, json=body).json()
    assert {k: entry[k] for k in body} == body


def test_applying_twice_and_retrying_with_a_key_are_safe(api):
    watch(api, NEAR)
    pid = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]["id"]
    key = {"Idempotency-Key": "apply-update-0001"}
    first = api.post(APPROVE, path_params={"proposal_id": pid}, headers=key)
    replay = api.post(APPROVE, path_params={"proposal_id": pid}, headers=key)
    again = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "low"})  # already applied: no-op
    assert [r.status_code for r in (first, replay, again)] == [200, 200, 200]
    assert replay.headers["Idempotent-Replayed"] == "true" and replay.json() == first.json()
    assert again.json()["priority"] == "critical" and entry_of(api, NEAR)["priority"] == "critical"


def test_an_update_for_an_object_no_longer_watched_is_a_conflict(api, seeded):
    watch(api, NEAR)
    pid = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]["id"]
    seeded.execute("DELETE FROM watchlist")
    r = api.post(APPROVE, path_params={"proposal_id": pid})
    assert r.status_code == 409 and r.json()["code"] == "INVALID_TRANSITION"
    assert "no longer on the watchlist" in r.json()["message"]
    assert count(seeded, "SELECT count(*) FROM watchlist") == 0  # nothing re-added


def test_rejecting_an_update_leaves_the_entry_and_is_not_proposed_again(api):
    watch(api, NEAR, "low", 2.0)
    pid = by_ref(api.post(ANALYZE, json=RULES_ONLY).json())[NEAR]["id"]
    assert api.post(REJECT, path_params={"proposal_id": pid}).json()["status"] == "rejected"
    assert entry_of(api, NEAR)["priority"] == "low"
    assert NEAR not in by_ref(api.post(ANALYZE, json=RULES_ONLY).json())


# --------------------------------------------------------------------------- the agent


def test_the_agent_sees_updates_and_must_raise_the_priority(seeded):
    api = client_for(seeded, None)
    watch(api, NEAR, "low", 2.0)

    def policy(turn_no: int, ids: list[str], messages: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            near = next(c for c in json.loads(messages[1]["content"])["candidates"] if c["neo_reference_id"] == NEAR)
            assert near["kind"] == "update" and near["rules_suggest"] == "critical"
            assert near["watchlist_entry"] == {"priority": "low", "alert_threshold_ld": 2.0}
            return [decide(item(NEAR, priority="low", reason="Keep it as it is, the pass was close but fine."),
                           *[item(i) for i in ids if i != NEAR])]
        if turn_no == 1:
            return [decide(item(NEAR, priority="critical", threshold=2.5,
                                reason="Passed 0.8 LD, inside the 2 LD threshold: raise to critical."))]
        return "done"

    chat = ScriptedChat(policy)
    body = client_for(seeded, chat).post(ANALYZE, json={}).json()
    near = by_ref(body)[NEAR]
    assert (near["kind"], near["source"], near["suggested_priority"], near["suggested_alert_threshold_ld"]) == (
        "update", "agent", "critical", 2.5)
    decide_result = next(r for m in chat.requests[1] if m.get("role") == "tool"
                         for r in [json.loads(m["content"])] if r.get("errors"))
    assert "must raise the priority above low" in decide_result["errors"][0]["error"]


def test_an_update_the_agent_skips_is_dismissed_and_can_still_be_applied(seeded):
    api = client_for(seeded, None)
    watch(api, NEAR, "low", 2.0)

    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return [decide(item(NEAR, "skip", None, reason="Already handled by the operator's own alert."),
                           *[item(i) for i in ids if i != NEAR])]
        return "done"

    body = client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={}).json()
    assert [s["neo_reference_id"] for s in body["skipped"]] == [NEAR]
    dismissed = api.get(LIST, params={"status": "dismissed"}).json()["items"]
    assert [(p["neo_reference_id"], p["kind"]) for p in dismissed] == [(NEAR, "update")]
    entry = api.post(APPROVE, path_params={"proposal_id": dismissed[0]["id"]}, json={"priority": "high"}).json()
    assert entry["priority"] == "high"  # the operator overrules the agent


def test_both_kinds_in_one_run(api):
    watch(api, NEAR)
    body = api.post(ANALYZE, json=RULES_ONLY).json()
    assert {p["neo_reference_id"]: p["kind"] for p in body["proposals"]} == {
        NEAR: "update", ZOOZVE: "watch", KF54: "watch"}


@pytest.mark.parametrize(("threshold", "message"), [
    (0.5, "would not alert on this candidate's own pass at 0.8 LD"),  # NEAR passed 0.8 LD
    (1.5, "must not lower the alert threshold from 2 LD"),            # watched with 2 LD
])
def test_an_update_may_not_make_alerts_rarer(seeded, threshold, message):
    """A lower threshold alerts on fewer passes: an update raising urgency must not lower it (found in review)."""
    api = client_for(seeded, None)
    watch(api, NEAR, "low", 2.0)

    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            return [decide(item(NEAR, priority="critical", threshold=threshold,
                                reason="Flag its close approaches earlier with a tighter threshold."),
                           *[item(i) for i in ids if i != NEAR])]
        if turn_no == 1:
            return [decide(item(NEAR, priority="critical", threshold=2.0, reason="Raise to critical, keep 2 LD."))]
        return "done"

    chat = ScriptedChat(policy)
    near = by_ref(client_for(seeded, chat).post(ANALYZE, json={}).json())[NEAR]
    assert (near["suggested_priority"], near["suggested_alert_threshold_ld"]) == ("critical", 2.0)
    errors = [r["errors"][0]["error"] for m in chat.requests[1] if m.get("role") == "tool"
              for r in [json.loads(m["content"])] if r.get("errors")]
    assert errors and message in errors[0]


def test_the_briefing_says_when_each_pass_was(seeded):
    seen: list[dict[str, Any]] = []

    def policy(turn_no: int, ids: list[str], messages: list[dict[str, Any]]) -> Calls | str:
        if turn_no == 0:
            seen.extend(json.loads(messages[1]["content"])["candidates"])
            return [decide(*[item(i) for i in ids])]
        return "done"

    client_for(seeded, ScriptedChat(policy)).post(ANALYZE, json={})
    when = {c["neo_reference_id"]: c["pass"]["when"] for c in seen}
    assert when[NEAR] == "about 2 days ago" and when[ZOOZVE] == "about 20 days ago"  # today is 2026-11-22
