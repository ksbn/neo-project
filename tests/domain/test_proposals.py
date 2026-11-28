"""Watchlist Analyst selection rules and deterministic reasons (ADR 0004)."""

from __future__ import annotations

from datetime import date

import pytest

from planetary_defense.domain.anomaly_rules import AlertThresholds
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import (
    ApprovalChoice,
    Candidate,
    ProposalCriteria,
    most_significant,
    rule_reason,
)

C = ProposalCriteria()


def cand(ref: str = "1", day: str = "2026-12-01", ld: float = 3.0, kms: float = 10.0, dm: float | None = 100.0,
         pha: bool = False, kind: str = "predicted") -> Candidate:
    return Candidate(ref, f"({ref})", date.fromisoformat(day), kind, ld, kms, dm, pha, None,  # type: ignore[arg-type]
                     C.triggers(ld, kms, dm, pha))


@pytest.mark.parametrize(("ld", "kms", "dm", "pha", "expected"), [
    (4.9, 10, 100, False, ("close_pass",)),
    (5.0, 10, 100, False, ("close_pass",)),                    # inclusive
    (5.1, 10, 100, False, ()),
    (19.0, 10, 100, True, ("hazardous_close_pass",)),
    (21.0, 10, 100, True, ()),
    (15.0, 30, 100, False, ("fast_close_pass",)),
    (25.0, 40, 100, False, ()),                                # fast but not close
    (45.0, 10, 1200, False, ("large_object",)),
    (55.0, 10, 1200, False, ()),
    (40.0, 10, None, True, ()),                                # unknown size never counts as large
    (0.5, 35, 2000, True, ("close_pass", "hazardous_close_pass", "fast_close_pass", "large_object")),
])
def test_triggers(ld, kms, dm, pha, expected):
    assert C.triggers(ld, kms, dm, pha) == expected


def test_criteria_follow_the_alert_thresholds():
    c = ProposalCriteria.from_thresholds(AlertThresholds(warning_ld=3, hazardous_close_ld=12, high_velocity_km_s=25,
                                                         large_diameter_km=0.5))
    assert (c.close_ld, c.hazardous_ld, c.fast_km_s, c.large_m) == (3, 12, 25, 500)
    assert c.widest_ld == 50


def test_one_candidate_per_object_strongest_trigger_then_closest():
    passes = [
        cand("A", "2026-12-01", ld=40, dm=1500),               # large only
        cand("A", "2027-03-01", ld=4.0),                       # close: wins for A
        cand("B", "2026-12-05", ld=2.0),                       # closer close pass: B ranks first
        cand("C", "2026-12-09", ld=60),                        # no trigger: dropped
    ]
    best = most_significant(passes)
    assert [(c.neo_reference_id, c.approach_date.isoformat()) for c in best] == [("B", "2026-12-05"),
                                                                                  ("A", "2027-03-01")]


def test_rule_reason_is_deterministic_and_states_the_numbers():
    c = Candidate("7", "(2026 AB)", date(2026, 11, 20), "recorded", 0.8, 25.04, 20.0, True, Severity.CRITICAL,
                  C.triggers(0.8, 25.04, 20.0, True))
    text = rule_reason(c)
    assert text == ("Potentially hazardous object up to 20 m across passed 0.80 LD from Earth on 2026-11-20 at "
                    "25.0 km/s. Proposed because it is a very close pass and a potentially hazardous object passing "
                    "close.")
    assert rule_reason(c) == text
    assert "is predicted to pass" in rule_reason(cand(dm=None)) and "across" not in rule_reason(cand(dm=None))


def test_metrics_snapshot_matches_the_contract_shape():
    m = cand(ld=3.123456).metrics()
    assert m == {"approach_date": "2026-12-01", "approach_kind": "predicted", "miss_distance_ld": 3.1235,
                 "relative_velocity_km_s": 10.0, "estimated_diameter_max_m": 100.0, "is_potentially_hazardous": False,
                 "alert_level": None, "triggers": ["close_pass"]}


def test_approval_fingerprint_depends_on_content_only():
    a = ApprovalChoice("high", 10.0, "n", ("a", "b"))
    assert a.fingerprint() == ApprovalChoice("high", 10.0, "n", ("a", "b")).fingerprint()
    assert a.fingerprint() != ApprovalChoice("low", 10.0, "n", ("a", "b")).fingerprint()
    assert ApprovalChoice().fingerprint() != a.fingerprint()
