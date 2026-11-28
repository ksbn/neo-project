"""Watchlist Analyst over REST (ADR 0004): proposals only, human approval, safe retries, LLM fallback.

Every response is validated against openapi.yaml by :class:`ContractClient`. The LLM is a fake: no
network, no provider account, no Claude.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext

import psycopg
import pytest
from fastapi.testclient import TestClient

from planetary_defense.api.app import create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.domain.proposals import Provider
from planetary_defense.domain.units import LUNAR_DISTANCE_KM
from planetary_defense.infrastructure.db import connect

from .conftest import BARE, FAST, KF54, NEAR, TODAY, ZOOZVE, seed
from contract import ContractClient

ANALYZE = "/watchlist-proposals/analyze"
LIST = "/watchlist-proposals"
APPROVE = "/watchlist-proposals/{proposal_id}/approve"
REJECT = "/watchlist-proposals/{proposal_id}/reject"
RULES_ONLY = {"use_llm": False}


class FakeLlm:
    """Satisfies LlmClient. ``answer`` is the reply text, or a callable given the candidates' IDs."""

    provider: Provider = "groq"
    model: str = "llama-3.1-8b-instant"

    def __init__(self, answer: str | Callable[[list[str]], str] | Exception) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        if isinstance(self.answer, Exception):
            raise self.answer
        if callable(self.answer):
            return self.answer([c["neo_reference_id"] for c in json.loads(user)["candidates"]])
        return self.answer


def llm_reasons(ids: list[str]) -> str:
    return json.dumps({"proposals": [{"neo_reference_id": i, "reason": f"LLM: object {i} merits a closer look."}
                                     for i in ids]})


def client_for(conn: psycopg.Connection, llm: FakeLlm | None = None) -> ContractClient:
    app = create_app(lambda: nullcontext(conn), today=lambda: TODAY, llm=llm,
                     read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000))
    return ContractClient(TestClient(app, raise_server_exceptions=False))


def count(conn: psycopg.Connection, table: str, where: str = "TRUE") -> int:
    row = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()  # type: ignore[arg-type]
    return row[0] if row else 0


def proposal_of(api: ContractClient, ref: str) -> dict:
    items = api.get(LIST, params={"limit": 100}).json()["items"]
    return next(p for p in items if p["neo_reference_id"] == ref)


@pytest.fixture
def analyzed(api: ContractClient) -> dict[str, dict]:
    """Rule-based proposals for the seed, by object ID."""
    body = api.post(ANALYZE, json=RULES_ONLY).json()
    return {p["neo_reference_id"]: p for p in body["proposals"]}


# --------------------------------------------------------------------------- analysis


def test_analysis_proposes_but_never_watches(api, seeded):
    r = api.post(ANALYZE, json=RULES_ONLY)
    assert r.status_code == 200
    body = r.json()
    assert [p["neo_reference_id"] for p in body["proposals"]] == [NEAR, ZOOZVE, KF54]  # strongest first
    assert {p["status"] for p in body["proposals"]} == {"pending"}
    assert (body["candidates"], body["created"], body["updated"], body["unchanged"]) == (3, 3, 0, 0)
    assert (body["source"], body["provider"], body["model"], body["fallback_used"], body["fallback_reason"]) == (
        "rules", None, None, False, None)
    near = body["proposals"][0]
    assert near["metrics_snapshot"]["triggers"] == ["close_pass"]
    assert near["metrics_snapshot"]["alert_level"] == "critical"
    assert near["reason"].startswith("Object up to 20 m across passed 0.80 LD from Earth on 2026-11-20")
    assert (near["decided_at"], near["watchlist_entry_id"]) == (None, None)
    assert count(seeded, "watchlist") == 0  # nothing reaches the watchlist without approval
    assert FAST not in {p["neo_reference_id"] for p in body["proposals"]}  # fast but 50 LD away
    assert BARE not in {p["neo_reference_id"] for p in body["proposals"]}


def test_an_empty_body_uses_the_defaults_and_without_a_provider_the_rules_write_the_reasons(api):
    body = api.post(ANALYZE).json()
    assert body["created"] == 3 and body["source"] == "rules"
    assert (body["fallback_used"], body["fallback_reason"]) == (True, "no LLM provider is configured")


def test_rerunning_the_analysis_creates_no_duplicates(api, seeded):
    api.post(ANALYZE, json=RULES_ONLY)
    again = api.post(ANALYZE, json=RULES_ONLY).json()
    assert (again["candidates"], again["created"], again["updated"], again["unchanged"]) == (3, 0, 0, 3)
    assert again["proposals"] == []
    assert count(seeded, "watchlist_proposals") == 3


def test_max_proposals_caps_one_run_and_the_next_run_continues(api):
    first = api.post(ANALYZE, json={**RULES_ONLY, "max_proposals": 1}).json()
    assert [p["neo_reference_id"] for p in first["proposals"]] == [NEAR]
    second = api.post(ANALYZE, json={**RULES_ONLY, "max_proposals": 5}).json()
    assert [p["neo_reference_id"] for p in second["proposals"]] == [ZOOZVE, KF54]
    assert second["unchanged"] == 1


def test_objects_already_watched_are_not_proposed(api):
    assert api.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}).status_code == 201
    body = api.post(ANALYZE, json=RULES_ONLY).json()
    assert body["candidates"] == 2 and ZOOZVE not in {p["neo_reference_id"] for p in body["proposals"]}


def test_a_newer_stronger_pass_refreshes_the_pending_proposal_instead_of_adding_one(api, seeded):
    api.post(ANALYZE, json=RULES_ONLY)
    before = proposal_of(api, ZOOZVE)
    assert before["metrics_snapshot"]["triggers"] == ["hazardous_close_pass"]
    # The cached orbit now predicts a much closer pass next year: a stronger reason to watch.
    seeded.execute("INSERT INTO orbit_approaches (neo_reference_id, close_approach_date, relative_velocity_km_s,"
                   " miss_distance_km) VALUES (%s, '2027-06-01', 9.1, %s)", (ZOOZVE, 3.0 * LUNAR_DISTANCE_KM))
    later = api.post(ANALYZE, json=RULES_ONLY).json()
    assert (later["created"], later["updated"], later["unchanged"]) == (0, 1, 2)
    after = proposal_of(api, ZOOZVE)
    assert after["id"] == before["id"] and after["status"] == "pending"
    assert after["metrics_snapshot"]["approach_date"] == "2027-06-01"
    assert after["metrics_snapshot"]["approach_kind"] == "predicted"
    assert after["metrics_snapshot"]["triggers"] == ["close_pass", "hazardous_close_pass"]
    assert after["updated_at"] > before["updated_at"] and after["created_at"] == before["created_at"]
    assert count(seeded, "watchlist_proposals", f"neo_reference_id = '{ZOOZVE}'") == 1


def test_a_decided_object_gets_a_new_proposal_only_for_a_new_pass(api, seeded):
    first = api.post(ANALYZE, json=RULES_ONLY).json()
    pid = next(p["id"] for p in first["proposals"] if p["neo_reference_id"] == ZOOZVE)
    api.post(REJECT, path_params={"proposal_id": pid})
    assert api.post(ANALYZE, json=RULES_ONLY).json()["created"] == 0
    seeded.execute("INSERT INTO orbit_approaches (neo_reference_id, close_approach_date, relative_velocity_km_s,"
                   " miss_distance_km) VALUES (%s, '2027-06-01', 9.1, %s)", (ZOOZVE, 3.0 * LUNAR_DISTANCE_KM))
    again = api.post(ANALYZE, json=RULES_ONLY).json()
    assert [p["neo_reference_id"] for p in again["proposals"]] == [ZOOZVE] and again["created"] == 1
    assert count(seeded, "watchlist_proposals", f"neo_reference_id = '{ZOOZVE}'") == 2  # history kept


# --------------------------------------------------------------------------- the LLM and its fallback


def test_the_llm_writes_the_reasons_but_the_rules_choose_the_objects(seeded):
    llm = FakeLlm(llm_reasons)
    body = client_for(seeded, llm).post(ANALYZE, json={}).json()
    assert (body["source"], body["provider"], body["model"], body["fallback_used"]) == (
        "llm", "groq", "llama-3.1-8b-instant", False)
    assert {p["reason"] for p in body["proposals"]} == {f"LLM: object {i} merits a closer look."
                                                         for i in (NEAR, ZOOZVE, KF54)}
    assert {(p["source"], p["provider"]) for p in body["proposals"]} == {("llm", "groq")}
    (system, user), = llm.calls
    assert "JSON only" in system
    sent = json.loads(user)["candidates"]
    assert [c["neo_reference_id"] for c in sent] == [NEAR, ZOOZVE, KF54]
    assert sent[0]["miss_distance_ld"] == pytest.approx(0.8, abs=1e-3) and sent[0]["triggers"] == ["close_pass"]


def test_use_llm_false_skips_the_provider(seeded):
    llm = FakeLlm(llm_reasons)
    body = client_for(seeded, llm).post(ANALYZE, json=RULES_ONLY).json()
    assert body["source"] == "rules" and not body["fallback_used"] and llm.calls == []


@pytest.mark.parametrize(("answer", "reason"), [
    (LlmUnavailable("groq rate-limited"), "groq rate-limited"),
    (LlmUnavailable("groq timed out after 30 s"), "groq timed out after 30 s"),
    ("Here are some thoughts about asteroids!", "the LLM's answer did not match the required JSON schema"),
    ('{"proposals": [{"neo_reference_id": "1", "reason": "short"}]}',
     "the LLM's answer did not match the required JSON schema"),
    (json.dumps({"proposals": [{"neo_reference_id": "4242", "reason": "An object the model invented itself."}]}),
     "groq returned no usable reasons"),
])
def test_any_llm_failure_falls_back_to_the_rules(seeded, answer, reason):
    body = client_for(seeded, FakeLlm(answer)).post(ANALYZE, json={}).json()
    assert body["created"] == 3
    assert (body["source"], body["provider"], body["model"]) == ("rules", None, None)
    assert (body["fallback_used"], body["fallback_reason"]) == (True, reason)
    assert {p["source"] for p in body["proposals"]} == {"rules"}
    assert "4242" not in {p["neo_reference_id"] for p in body["proposals"]}


def test_candidates_the_llm_skipped_get_rule_reasons(seeded):
    body = client_for(seeded, FakeLlm(lambda ids: llm_reasons(ids[:1]))).post(ANALYZE, json={}).json()
    assert body["source"] == "llm" and body["fallback_used"]
    assert body["fallback_reason"] == "groq skipped 2 candidate(s); the rules wrote those reasons"
    assert [p["source"] for p in body["proposals"]] == ["llm", "rules", "rules"]


def test_the_llm_is_not_called_when_nothing_is_new(seeded):
    llm = FakeLlm(llm_reasons)
    api = client_for(seeded, llm)
    api.post(ANALYZE, json={})
    api.post(ANALYZE, json={})
    assert len(llm.calls) == 1


# --------------------------------------------------------------------------- listing


def test_listing_filters_by_status_and_pages(api, analyzed):
    api.post(REJECT, path_params={"proposal_id": analyzed[KF54]["id"]})
    page = api.get(LIST, params={"limit": 2}).json()
    assert page["pagination"] == {"total": 3, "limit": 2, "offset": 0, "next_offset": 2, "prev_offset": None}
    assert len(page["items"]) == 2
    pending = api.get(LIST, params={"status": "pending"}).json()
    assert {p["neo_reference_id"] for p in pending["items"]} == {NEAR, ZOOZVE}
    rejected = api.get(LIST, params={"status": "rejected"}).json()["items"]
    assert [p["neo_reference_id"] for p in rejected] == [KF54]


def test_an_unknown_status_filter_is_400(api):
    r = api.get(LIST, params={"status": "maybe"})
    assert r.status_code == 400 and r.json()["details"][0]["field"] == "query.status"


# --------------------------------------------------------------------------- approval


def test_approval_adds_exactly_one_watchlist_entry(api, seeded, analyzed):
    pid = analyzed[NEAR]["id"]
    r = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "critical", "tags": ["close"]})
    assert r.status_code == 201
    entry = r.json()
    assert (entry["neo_reference_id"], entry["priority"], entry["tags"], entry["proposal_id"]) == (
        NEAR, "critical", ["close"], pid)
    assert entry["note"] == analyzed[NEAR]["reason"]  # the reason is kept with the entry
    assert r.headers["Location"] == f"/api/v1/objects/{NEAR}" and r.headers["Idempotent-Replayed"] == "false"
    proposal = proposal_of(api, NEAR)
    assert proposal["status"] == "approved" and proposal["watchlist_entry_id"] == entry["id"]
    assert proposal["decided_at"] is not None
    assert api.get("/watchlist").json()["items"] == [entry]  # GET /watchlist shows approved entries
    assert count(seeded, "watchlist") == 1


def test_approving_twice_returns_the_same_entry_with_200(api, seeded, analyzed):
    pid = analyzed[NEAR]["id"]
    first = api.post(APPROVE, path_params={"proposal_id": pid})
    second = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "low"})
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json() == first.json() and "Location" not in second.headers
    assert count(seeded, "watchlist") == 1


def test_an_idempotency_key_replays_the_original_response(api, seeded, analyzed):
    pid, key = analyzed[NEAR]["id"], {"Idempotency-Key": "approve-near-0001"}
    first = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "high"}, headers=key)
    retry = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "high"}, headers=key)
    assert (first.status_code, retry.status_code) == (201, 201)
    assert retry.headers["Idempotent-Replayed"] == "true" and retry.json() == first.json()
    assert count(seeded, "watchlist") == 1


def test_the_same_key_with_a_different_payload_is_422(api, analyzed):
    pid, key = analyzed[NEAR]["id"], {"Idempotency-Key": "approve-near-0002"}
    api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "high"}, headers=key)
    r = api.post(APPROVE, path_params={"proposal_id": pid}, json={"priority": "low"}, headers=key)
    assert r.status_code == 422 and r.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert r.json()["details"][0]["field"] == "header.Idempotency-Key"


def test_the_same_key_on_another_proposal_is_a_different_request(api, seeded, analyzed):
    key = {"Idempotency-Key": "approve-shared-0003"}
    a = api.post(APPROVE, path_params={"proposal_id": analyzed[NEAR]["id"]}, headers=key)
    b = api.post(APPROVE, path_params={"proposal_id": analyzed[KF54]["id"]}, headers=key)
    assert (a.status_code, b.status_code) == (201, 201) and a.json()["id"] != b.json()["id"]
    assert count(seeded, "watchlist") == 2


def test_an_object_watched_meanwhile_is_linked_not_duplicated(api, seeded, analyzed):
    manual = api.post("/watchlist", json={"neo_reference_id": ZOOZVE, "priority": "high"}).json()
    r = api.post(APPROVE, path_params={"proposal_id": analyzed[ZOOZVE]["id"]})
    assert r.status_code == 200
    assert r.json()["id"] == manual["id"] and r.json()["proposal_id"] == analyzed[ZOOZVE]["id"]
    assert r.json()["priority"] == "high"  # the operator's own entry is not overwritten
    assert count(seeded, "watchlist") == 1


def test_an_approved_proposal_whose_entry_was_removed_is_409(api, seeded, analyzed):
    pid = analyzed[NEAR]["id"]
    api.post(APPROVE, path_params={"proposal_id": pid})
    seeded.execute("DELETE FROM watchlist")
    r = api.post(APPROVE, path_params={"proposal_id": pid})
    assert r.status_code == 409 and r.json()["code"] == "INVALID_TRANSITION"


# --------------------------------------------------------------------------- rejection


def test_rejection_is_final_and_idempotent(api, seeded, analyzed):
    pid = analyzed[KF54]["id"]
    r = api.post(REJECT, path_params={"proposal_id": pid})
    assert r.status_code == 200 and r.json()["status"] == "rejected" and r.json()["decided_at"] is not None
    again = api.post(REJECT, path_params={"proposal_id": pid})
    assert again.status_code == 200 and again.json() == r.json()
    rerun = api.post(ANALYZE, json=RULES_ONLY).json()
    assert KF54 not in {p["neo_reference_id"] for p in rerun["proposals"]}  # the same pass is not proposed again
    assert count(seeded, "watchlist") == 0


def test_a_rejected_proposal_cannot_be_approved(api, seeded, analyzed):
    pid = analyzed[KF54]["id"]
    api.post(REJECT, path_params={"proposal_id": pid})
    r = api.post(APPROVE, path_params={"proposal_id": pid})
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "INVALID_TRANSITION" and body["details"][0]["field"] == "path.proposal_id"
    assert count(seeded, "watchlist") == 0


def test_an_approved_proposal_cannot_be_rejected(api, analyzed):
    pid = analyzed[NEAR]["id"]
    api.post(APPROVE, path_params={"proposal_id": pid})
    r = api.post(REJECT, path_params={"proposal_id": pid})
    assert r.status_code == 409 and r.json()["code"] == "INVALID_TRANSITION"


# --------------------------------------------------------------------------- error shapes


@pytest.mark.parametrize("path", [APPROVE, REJECT])
def test_an_unknown_proposal_is_404(api, path):
    r = api.post(path, path_params={"proposal_id": str(uuid.uuid4())})
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"


@pytest.mark.parametrize("path", [APPROVE, REJECT])
def test_a_malformed_proposal_id_is_400(api, path):
    r = api.post(path, path_params={"proposal_id": "not-a-uuid"})
    assert r.status_code == 400 and r.json()["details"][0]["field"] == "path.proposal_id"


@pytest.mark.parametrize(("body", "status", "field"), [
    ({"max_proposals": 0}, 422, "body.max_proposals"),
    ({"max_proposals": 51}, 422, "body.max_proposals"),
    ({"max_proposals": "5"}, 422, "body.max_proposals"),  # strict: a string is not an integer
    ({"horizon_days": 0}, 422, "body.horizon_days"),
    ({"use_llm": "yes"}, 422, "body.use_llm"),
    ({"model": "gpt"}, 422, "body.model"),  # unknown fields are rejected
])
def test_invalid_analysis_requests_are_422(api, seeded, body, status, field):
    r = api.post(ANALYZE, json=body)
    assert r.status_code == status and r.json()["code"] == "VALIDATION_FAILED"
    assert r.json()["details"][0]["field"] == field
    assert count(seeded, "watchlist_proposals") == 0


def test_an_unreadable_analysis_body_is_400(api):
    r = api.post(ANALYZE, content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["code"] == "BAD_REQUEST"


@pytest.mark.parametrize(("body", "field"), [
    ({"priority": "urgent"}, "body.priority"),
    ({"tags": ["a", "a"]}, "body.tags"),
    ({"tags": ["Not Valid"]}, "body.tags.0"),
    ({"alert_threshold_ld": 0}, "body.alert_threshold_ld"),
    ({"note": "x" * 501}, "body.note"),
    ({"neo_reference_id": NEAR}, "body.neo_reference_id"),  # the object comes from the proposal
])
def test_invalid_approval_bodies_are_422_and_change_nothing(api, seeded, analyzed, body, field):
    r = api.post(APPROVE, path_params={"proposal_id": analyzed[NEAR]["id"]}, json=body)
    assert r.status_code == 422 and r.json()["details"][0]["field"] == field
    assert count(seeded, "watchlist") == 0 and proposal_of(api, NEAR)["status"] == "pending"


# --------------------------------------------------------------------------- concurrency (committed connections)


@pytest.fixture
def committed(db_schema) -> Iterator[Callable[[], object]]:
    cfg, schema = db_schema

    @contextmanager
    def fresh() -> Iterator[psycopg.Connection]:
        with connect(cfg, connect_timeout=3, options=f"-c search_path={schema}") as c:
            yield c

    with fresh() as conn:
        seed(conn)
        conn.commit()
    try:
        yield fresh
    finally:
        with fresh() as conn:
            conn.execute("TRUNCATE watchlist, watchlist_proposals, idempotency_keys, anomaly_alerts, orbit_approaches,"
                         " orbital_elements, close_approaches, asteroids")


def race(app, n: int, call: Callable[[ContractClient], object]) -> list:
    barrier, results = threading.Barrier(n), []

    def attempt() -> None:
        with TestClient(app) as client:
            barrier.wait()
            results.append(call(ContractClient(client)))

    threads = [threading.Thread(target=attempt) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_concurrent_analyses_never_duplicate_proposals(committed):
    app = create_app(committed, today=lambda: TODAY, read_limiter=RateLimiter(100, 100),
                     write_limiter=RateLimiter(100, 100))
    results = race(app, 3, lambda c: c.post(ANALYZE, json=RULES_ONLY))
    assert {r.status_code for r in results} == {200}
    assert sum(r.json()["created"] for r in results) == 3
    with committed() as conn:
        assert count(conn, "watchlist_proposals") == 3 and count(conn, "watchlist") == 0


def test_concurrent_approvals_add_one_entry(committed):
    app = create_app(committed, today=lambda: TODAY, read_limiter=RateLimiter(100, 100),
                     write_limiter=RateLimiter(100, 100))
    with TestClient(app) as client:
        pid = ContractClient(client).post(ANALYZE, json=RULES_ONLY).json()["proposals"][0]["id"]
    results = race(app, 3, lambda c: c.post(APPROVE, path_params={"proposal_id": pid}))
    assert sorted(r.status_code for r in results) == [200, 200, 201]
    assert len({r.json()["id"] for r in results}) == 1
    with committed() as conn:
        assert count(conn, "watchlist") == 1
