"""Watchlist Analyst: which objects are worth proposing, and why (ADR 0004). Pure: no I/O.

Selection is deterministic and always made here; a language model may only reword the reason
(:mod:`application.watchlist_analyst`). The criteria follow the alert thresholds, so the analyst and
the anomaly rules agree on what "close" means.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Final, Literal

from planetary_defense.domain.anomaly_rules import AlertThresholds
from planetary_defense.domain.models import Severity

Trigger = Literal["close_pass", "hazardous_close_pass", "fast_close_pass", "large_object"]
ApproachKind = Literal["recorded", "predicted"]
ReasonSource = Literal["agent", "llm", "rules"]  # llm: reason-only proposals made before ADR 0005
PriorityName = Literal["low", "medium", "high", "critical"]
Provider = Literal["openrouter", "gemini", "groq", "ollama"]

#: How strongly each trigger argues for watching (highest first in the ranking).
TRIGGER_WEIGHT: Final[dict[Trigger, int]] = {
    "close_pass": 4, "hazardous_close_pass": 3, "fast_close_pass": 2, "large_object": 1,
}


class ProposalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    DISMISSED = "dismissed"  # the agent decided it isn't worth watching (ADR 0006); the operator may overrule


@dataclass(frozen=True)
class ProposalCriteria:
    """When an object becomes a candidate. Distances in lunar distances (LD)."""

    close_ld: float = 5.0
    hazardous_ld: float = 20.0
    fast_km_s: float = 30.0
    fast_ld: float = 20.0
    large_m: float = 1000.0
    large_ld: float = 50.0

    @classmethod
    def from_thresholds(cls, t: AlertThresholds) -> ProposalCriteria:
        return cls(close_ld=t.warning_ld, hazardous_ld=t.hazardous_close_ld, fast_km_s=t.high_velocity_km_s,
                   large_m=t.large_diameter_km * 1000)

    @property
    def widest_ld(self) -> float:
        return max(self.close_ld, self.hazardous_ld, self.fast_ld, self.large_ld)

    def triggers(self, miss_ld: float, velocity_km_s: float, diameter_max_m: float | None,
                 hazardous: bool) -> tuple[Trigger, ...]:
        found: list[Trigger] = []
        if miss_ld <= self.close_ld:
            found.append("close_pass")
        if hazardous and miss_ld <= self.hazardous_ld:
            found.append("hazardous_close_pass")
        if velocity_km_s >= self.fast_km_s and miss_ld <= self.fast_ld:
            found.append("fast_close_pass")
        if diameter_max_m is not None and diameter_max_m >= self.large_m and miss_ld <= self.large_ld:
            found.append("large_object")
        return tuple(found)


@dataclass(frozen=True)
class Candidate:
    """One object's most significant qualifying pass."""

    neo_reference_id: str
    name: str
    approach_date: date
    approach_kind: ApproachKind
    miss_distance_ld: float
    relative_velocity_km_s: float
    estimated_diameter_max_m: float | None
    is_potentially_hazardous: bool
    alert_level: Severity | None
    triggers: tuple[Trigger, ...]

    @property
    def rank(self) -> tuple[int, float, date]:
        """Sort key: strongest trigger first, then the closest pass, then the soonest."""
        return (-max(TRIGGER_WEIGHT[t] for t in self.triggers), self.miss_distance_ld, self.approach_date)

    def metrics(self) -> dict[str, Any]:
        """The snapshot stored with the proposal (``ProposalMetrics`` in openapi.yaml)."""
        return {
            "approach_date": self.approach_date.isoformat(), "approach_kind": self.approach_kind,
            "miss_distance_ld": round(self.miss_distance_ld, 4),
            "relative_velocity_km_s": round(self.relative_velocity_km_s, 4),
            "estimated_diameter_max_m": (round(self.estimated_diameter_max_m, 1)
                                         if self.estimated_diameter_max_m is not None else None),
            "is_potentially_hazardous": self.is_potentially_hazardous,
            "alert_level": self.alert_level.name.lower() if self.alert_level is not None else None,
            "triggers": list(self.triggers),
        }


def most_significant(candidates: Iterable[Candidate]) -> list[Candidate]:
    """One candidate per object (its strongest pass), strongest objects first."""
    best: dict[str, Candidate] = {}
    for c in candidates:
        if not c.triggers:
            continue
        current = best.get(c.neo_reference_id)
        if current is None or c.rank < current.rank:
            best[c.neo_reference_id] = c
    return sorted(best.values(), key=lambda c: (c.rank, c.neo_reference_id))


def _ld(value: float) -> str:
    return f"{value:.2f} LD" if value < 10 else f"{value:.1f} LD"


TRIGGER_TEXT: Final[dict[Trigger, str]] = {
    "close_pass": "a very close pass",
    "hazardous_close_pass": "a potentially hazardous object passing close",
    "fast_close_pass": "a fast, close pass",
    "large_object": "a large object passing relatively close",
}


def rule_reason(c: Candidate) -> str:
    """A deterministic one-to-two-sentence reason from the pass's numbers."""
    what = "Potentially hazardous object" if c.is_potentially_hazardous else "Object"
    size = f" up to {c.estimated_diameter_max_m:,.0f} m across" if c.estimated_diameter_max_m else ""
    verb = "passed" if c.approach_kind == "recorded" else "is predicted to pass"
    first = (f"{what}{size} {verb} {_ld(c.miss_distance_ld)} from Earth on {c.approach_date.isoformat()} "
             f"at {c.relative_velocity_km_s:.1f} km/s.")
    why = " and ".join(TRIGGER_TEXT[t] for t in c.triggers)
    return f"{first} Proposed because it is {why}."


@dataclass(frozen=True)
class AgentStep:
    """One tool call of the investigation agent (ADR 0005), as stored in a proposal's trace."""

    tool: str
    arguments: dict[str, Any]
    result: str  # a short summary, at most 500 characters

    def to_json(self) -> dict[str, Any]:
        return {"tool": self.tool, "arguments": self.arguments, "result": self.result[:500]}


@dataclass(frozen=True)
class Reason:
    """Who decided and explained a proposal: the agent (with suggestions and a trace), or the rules."""

    text: str
    source: ReasonSource
    provider: Provider | None = None
    model: str | None = None
    suggested_priority: PriorityName | None = None
    suggested_alert_threshold_ld: float | None = None
    trace: tuple[AgentStep, ...] = ()


@dataclass(frozen=True)
class WatchlistProposal:
    id: str
    neo_reference_id: str
    name: str
    status: ProposalStatus
    reason: str
    metrics: dict[str, Any]
    source: ReasonSource
    provider: Provider | None
    model: str | None
    suggested_priority: PriorityName | None
    suggested_alert_threshold_ld: float | None
    trace: list[dict[str, Any]]
    created_at: datetime
    updated_at: datetime
    decided_at: datetime | None
    watchlist_entry_id: str | None


@dataclass(frozen=True)
class ApprovalChoice:
    """How the operator wants the approved object watched (all optional)."""

    priority: str = "medium"
    alert_threshold_ld: float | None = None
    note: str | None = None
    tags: tuple[str, ...] = ()

    def fingerprint(self) -> str:
        """SHA-256 of the canonical choice, for Idempotency-Key reuse checks."""
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()
