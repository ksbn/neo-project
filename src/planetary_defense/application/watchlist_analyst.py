"""The Watchlist Analyst (ADR 0004): propose objects to watch; never watch them without approval.

1. **Select** candidates with the deterministic rules in :mod:`domain.proposals`: recorded passes of
   the last 30 days and predicted passes within the horizon, one (strongest) pass per object,
   skipping objects already watched.
2. **Deduplicate** against stored proposals: a pass that was already proposed is never proposed
   again; a newer qualifying pass refreshes the object's pending proposal.
3. **Explain** the new or refreshed ones: a free LLM provider writes the reasons when configured,
   validated against a strict schema; anything else (no provider, rate limit, timeout, invalid
   JSON, a skipped candidate) gets the deterministic reason, and the result says so.
4. **Store** them as ``pending``. Only :meth:`approve` adds to the watchlist.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from planetary_defense.application.dashboard_service import score_upcoming
from planetary_defense.application.ports import (
    ApprovalOutcome,
    LlmClient,
    ObjectReader,
    ProposalStore,
    UpcomingReader,
)
from planetary_defense.domain.anomaly_rules import Rule
from planetary_defense.domain.catalog import IdempotencyClaim, ObjectQuery
from planetary_defense.domain.errors import LlmUnavailable
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import (
    ApprovalChoice,
    Candidate,
    ProposalCriteria,
    ProposalStatus,
    Provider,
    Reason,
    ReasonSource,
    WatchlistProposal,
    most_significant,
    rule_reason,
)
from planetary_defense.domain.units import km_to_ld

logger = logging.getLogger(__name__)

RECENT_DAYS: Final = 30
MAX_RECORDED: Final = 100
APPROVE_SCOPE: Final = "POST /watchlist-proposals/{proposal_id}/approve"

SYSTEM_PROMPT: Final = """\
You help the operator of a planetary-defense control room decide which near-Earth objects to put on \
their watchlist. For each candidate below, write a reason of one or two plain sentences (20 to 400 \
characters) explaining why it is worth watching, using only that candidate's numbers. Distances are in \
lunar distances (LD; 1 LD is the Moon's distance). Do not invent facts, objects or dates, and do not \
add or remove candidates.

Answer with JSON only, exactly in this shape:
{"proposals": [{"neo_reference_id": "<id from the input>", "reason": "<one or two sentences>"}]}\
"""


class _LlmItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    neo_reference_id: str
    reason: str = Field(min_length=20, max_length=400)


class _LlmAnswer(BaseModel):
    model_config = ConfigDict(extra="ignore")
    proposals: list[_LlmItem]


_FENCE: Final = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")


def parse_reasons(text: str, wanted: Iterable[str]) -> dict[str, str]:
    """Validated reasons by object ID; IDs the model invented are ignored. Raises LlmUnavailable."""
    try:
        answer = _LlmAnswer.model_validate(json.loads(_FENCE.sub("", text)))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise LlmUnavailable("the LLM's answer did not match the required JSON schema") from exc
    wanted = set(wanted)
    return {i.neo_reference_id: " ".join(i.reason.split()) for i in answer.proposals if i.neo_reference_id in wanted}


@dataclass(frozen=True)
class AnalysisOutcome:
    candidates: int
    created: int
    updated: int
    unchanged: int
    source: ReasonSource
    provider: Provider | None
    model: str | None
    fallback_used: bool
    fallback_reason: str | None
    proposals: list[WatchlistProposal] = field(default_factory=list)


class WatchlistAnalyst:
    def __init__(
        self,
        objects: ObjectReader,
        upcoming: UpcomingReader,
        store: ProposalStore,
        rules: Iterable[Rule],
        criteria: ProposalCriteria,
        *,
        llm: LlmClient | None = None,
        llm_missing_reason: str = "no LLM provider is configured",
    ) -> None:
        self._objects, self._upcoming, self._store = objects, upcoming, store
        self._rules, self._criteria = tuple(rules), criteria
        self._llm, self._llm_missing_reason = llm, llm_missing_reason

    # ------------------------------------------------------------------ selection

    def candidates(self, today: date, horizon_days: int) -> list[Candidate]:
        c, found = self._criteria, []
        recorded = self._objects.search(ObjectQuery(
            approach_from=today - timedelta(days=RECENT_DAYS), max_distance_ld=c.widest_ld, sort="distance",
            limit=MAX_RECORDED)).rows
        for row in recorded:
            a = row.latest_approach
            if a is None:
                continue
            diameter = row.estimated_diameter_max_km * 1000 if row.estimated_diameter_max_km else None
            miss = km_to_ld(a.miss_distance_km)
            found.append(Candidate(row.neo_reference_id, row.name, a.close_approach_date, "recorded", miss,
                                   a.relative_velocity_km_s, diameter, row.is_potentially_hazardous, row.alert_level,
                                   c.triggers(miss, a.relative_velocity_km_s, diameter, row.is_potentially_hazardous)))
        passes = [p for p in self._upcoming.upcoming_approaches(today, today + timedelta(days=horizon_days), 1000)
                  if km_to_ld(p.approach.miss_distance_km) <= c.widest_ld]
        worst: dict[tuple[str, date], Severity] = {}
        for alert in score_upcoming(passes, self._rules):
            if alert.close_approach_date is not None:
                key = (alert.neo_reference_id, alert.close_approach_date)
                worst[key] = max(worst.get(key, alert.severity), alert.severity)
        for p in passes:
            a = p.approach
            diameter = p.estimated_diameter_max_km * 1000 if p.estimated_diameter_max_km else None
            miss = km_to_ld(a.miss_distance_km)
            found.append(Candidate(p.neo_reference_id, p.name, a.close_approach_date, "predicted", miss,
                                   a.relative_velocity_km_s, diameter, p.is_potentially_hazardous,
                                   worst.get((p.neo_reference_id, a.close_approach_date)),
                                   c.triggers(miss, a.relative_velocity_km_s, diameter, p.is_potentially_hazardous)))
        watched = self._store.watched_ids()
        return [cand for cand in most_significant(found) if cand.neo_reference_id not in watched]

    # ------------------------------------------------------------------ analysis

    def analyze(self, today: date, *, max_proposals: int = 10, horizon_days: int = 365,
                use_llm: bool = True) -> AnalysisOutcome:
        candidates = self.candidates(today, horizon_days)
        known = self._store.proposed_passes([c.neo_reference_id for c in candidates])
        new, refresh, unchanged = [], [], 0
        for cand in candidates:
            passes = known.get(cand.neo_reference_id, {})
            if cand.approach_date in passes:
                unchanged += 1  # this pass was already proposed: pending, approved or rejected
            elif ProposalStatus.PENDING in passes.values():
                refresh.append(cand)
            else:
                new.append(cand)
        chosen = sorted(new + refresh, key=lambda c: c.rank)[:max_proposals]
        reasons, source, provider, model, fallback_reason = self._reasons(chosen, use_llm)

        written: list[WatchlistProposal] = []
        created = updated = 0
        for cand in chosen:
            reason = reasons[cand.neo_reference_id]
            if cand in refresh:
                proposal = self._store.refresh(cand, reason)
                updated += proposal is not None
            else:
                proposal = self._store.create(cand, reason)
                created += proposal is not None
            if proposal is None:
                unchanged += 1  # a concurrent run got there first
            else:
                written.append(proposal)
        return AnalysisOutcome(len(candidates), created, updated, unchanged, source, provider, model,
                               fallback_reason is not None, fallback_reason, written)

    def _reasons(self, chosen: list[Candidate], use_llm: bool
                 ) -> tuple[dict[str, Reason], ReasonSource, Provider | None, str | None, str | None]:
        """Reasons for each chosen candidate, and (source, provider, model, fallback_reason)."""
        rules = {c.neo_reference_id: Reason(rule_reason(c), "rules") for c in chosen}
        if not chosen or not use_llm:
            return rules, "rules", None, None, None
        if self._llm is None:
            return rules, "rules", None, None, self._llm_missing_reason
        llm = self._llm
        payload = json.dumps({"candidates": [{"neo_reference_id": c.neo_reference_id, "name": c.name,
                                              **c.metrics()} for c in chosen]}, ensure_ascii=False)
        try:
            written = parse_reasons(llm.complete_json(SYSTEM_PROMPT, payload), rules)
        except LlmUnavailable as exc:
            logger.warning("Watchlist Analyst falls back to rule-based reasons: %s", exc)
            return rules, "rules", None, None, str(exc)
        if not written:
            return rules, "rules", None, None, f"{llm.provider} returned no usable reasons"
        merged = {ref: Reason(written[ref], "llm", llm.provider, llm.model) if ref in written else r
                  for ref, r in rules.items()}
        missing = len(rules) - len(written)
        note = f"{llm.provider} skipped {missing} candidate(s); the rules wrote those reasons" if missing else None
        return merged, "llm", llm.provider, llm.model, note

    # ------------------------------------------------------------------ decisions

    def proposals(self, status: ProposalStatus | None, limit: int, offset: int) -> tuple[list[WatchlistProposal], int]:
        return self._store.proposals(status, limit, offset)

    def approve(self, proposal_id: str, choice: ApprovalChoice, idempotency_key: str | None = None) -> ApprovalOutcome:
        claim = (IdempotencyClaim(APPROVE_SCOPE.format(proposal_id=proposal_id), idempotency_key, choice.fingerprint())
                 if idempotency_key else None)
        return self._store.approve(proposal_id, choice, claim)

    def reject(self, proposal_id: str) -> WatchlistProposal:
        return self._store.reject(proposal_id)
