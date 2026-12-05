"""The Watchlist Analyst (ADR 0004, ADR 0005): propose objects to watch; never watch them without approval.

1. **Select** candidates with the deterministic rules in :mod:`domain.proposals`: recorded passes of
   the last 30 days and predicted passes within the horizon, one (strongest) pass per object,
   skipping objects already watched.
2. **Deduplicate** against stored proposals: a pass that was already proposed is never proposed
   again; a newer qualifying pass refreshes the object's pending proposal.
3. **Investigate** the first ``max_proposals`` new or refreshable candidates with the agent
   (:mod:`application.analyst_agent`) when a free LLM provider is configured: it proposes each one,
   with a reason, evidence, suggested priority and threshold, or skips it. Candidates it did not
   decide (no provider, rate limit, timeout, budget) get the deterministic rule proposal, and the
   result says so.
4. **Store** proposals as ``pending`` and the agent's skips as ``dismissed`` (ADR 0006), so the same
   pass is never sent to the agent again. Only :meth:`approve` adds to the watchlist.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Final

from planetary_defense.application import metrics as telemetry
from planetary_defense.application.analyst_agent import AgentOutcome, Investigator
from planetary_defense.application.ports import (
    ApprovalOutcome,
    ChatClient,
    ObjectReader,
    ProposalStore,
    UpcomingReader,
)
from planetary_defense.application.upcoming import score_upcoming
from planetary_defense.domain.anomaly_rules import Rule
from planetary_defense.domain.catalog import IdempotencyClaim, ObjectDetail, ObjectQuery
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
    update_candidate,
)
from planetary_defense.domain.units import km_to_ld

logger = logging.getLogger(__name__)

RECENT_DAYS: Final = 30
MAX_RECORDED: Final = 100
APPROVE_SCOPE: Final = "POST /watchlist-proposals/{proposal_id}/approve"


@dataclass(frozen=True)
class Skipped:
    neo_reference_id: str
    name: str
    reason: str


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
    agent_turns: int = 0
    skipped: list[Skipped] = field(default_factory=list)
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
        inspect: Callable[[str], ObjectDetail] | None = None,
        chat: ChatClient | None = None,
        chat_missing_reason: str = "no LLM provider is configured",
    ) -> None:
        """``inspect`` reads one object for the agent's tools (CatalogService.get_object); the agent needs it."""
        self._objects, self._upcoming, self._store = objects, upcoming, store
        self._rules, self._criteria = tuple(rules), criteria
        self._inspect, self._chat, self._chat_missing_reason = inspect, chat, chat_missing_reason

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
        # Unwatched objects may become 'watch' proposals; watched ones 'update' proposals (ADR 0008).
        watched = self._store.watched_entries()
        to_watch = most_significant(f for f in found if f.neo_reference_id not in watched)
        updates = most_significant(u for f in found if f.neo_reference_id in watched
                                   if (u := update_candidate(f, watched[f.neo_reference_id], c)) is not None)
        return sorted(to_watch + updates, key=lambda cand: (cand.rank, cand.neo_reference_id))

    # ------------------------------------------------------------------ analysis

    def analyze(self, today: date, *, max_proposals: int = 10, horizon_days: int = 365, now: datetime | None = None,
                use_llm: bool = True) -> AnalysisOutcome:
        """One analysis run, traced and measured (ADR 0009); the work is in :meth:`_analyze`."""
        with telemetry.tracer.start_as_current_span("watchlist_analyst.analyze") as span:
            span.set_attributes({"astraea.max_proposals": max_proposals, "astraea.horizon_days": horizon_days,
                                 "astraea.use_llm": use_llm})
            started = time.perf_counter()
            out = self._analyze(today, max_proposals=max_proposals, horizon_days=horizon_days, use_llm=use_llm,
                                now=now)
            run = {"source": out.source, "fallback": out.fallback_used}
            telemetry.ANALYSIS_RUNS.add(1, run)
            telemetry.ANALYSIS_DURATION.record(time.perf_counter() - started, run)
            if out.agent_turns:
                telemetry.AGENT_TURNS.record(out.agent_turns)
            for proposal in out.proposals:
                telemetry.PROPOSALS_WRITTEN.add(1, {"kind": proposal.kind, "status": "pending",
                                                    "source": proposal.source})
            for _ in out.skipped:
                telemetry.PROPOSALS_WRITTEN.add(1, {"status": "dismissed", "source": "agent"})
            span.set_attributes({"astraea.candidates": out.candidates, "astraea.created": out.created,
                                 "astraea.updated": out.updated, "astraea.source": out.source,
                                 "astraea.fallback": out.fallback_used, "astraea.agent_turns": out.agent_turns})
            if out.fallback_reason:
                span.add_event("rules stepped in", {"reason": out.fallback_reason})
            return out

    def _analyze(self, today: date, *, max_proposals: int = 10, horizon_days: int = 365, now: datetime | None = None,
                use_llm: bool = True) -> AnalysisOutcome:
        candidates = self.candidates(today, horizon_days)
        known = {kind: self._store.proposed_passes([c.neo_reference_id for c in candidates if c.kind == kind], kind)
                 for kind in ("watch", "update")}
        new, refresh, unchanged = [], [], 0
        for cand in candidates:
            passes = known[cand.kind].get(cand.neo_reference_id, {})
            if cand.approach_date in passes:
                unchanged += 1  # this pass was already proposed: pending, approved or rejected
            elif ProposalStatus.PENDING in passes.values():
                refresh.append(cand)
            else:
                new.append(cand)
        chosen = sorted(new + refresh, key=lambda c: c.rank)[:max_proposals]

        agent = (self._investigate(chosen, today, now) if chosen and use_llm and self._chat and self._inspect
                 else None)
        reasons: dict[str, Reason] = {}
        for cand in chosen:
            decision = agent.decisions.get(cand.neo_reference_id) if agent else None
            if decision is not None and self._chat is not None:
                reasons[cand.neo_reference_id] = Reason(
                    decision.reason, "agent", self._chat.provider, self._chat.model, decision.priority,
                    decision.alert_threshold_ld, agent.trace_of(cand.neo_reference_id) if agent else ())
            elif not (agent and cand.neo_reference_id in agent.skipped):
                # An update must say what to change, so the rules suggest it too (ADR 0008).
                reasons[cand.neo_reference_id] = Reason(
                    rule_reason(cand), "rules", suggested_priority=cand.suggested_priority,
                    suggested_alert_threshold_ld=cand.current.alert_threshold_ld if cand.current else None)

        written: list[WatchlistProposal] = []
        created = updated = 0
        for cand in chosen:
            reason = reasons.get(cand.neo_reference_id)
            if reason is None:
                continue  # the agent skipped it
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

        skipped = [Skipped(c.neo_reference_id, c.name, agent.skipped[c.neo_reference_id])
                   for c in chosen if agent and c.neo_reference_id in agent.skipped]
        if agent and self._chat is not None:
            for cand in chosen:
                why = agent.skipped.get(cand.neo_reference_id)
                if why is None:
                    continue
                dismissal = Reason(why, "agent", self._chat.provider, self._chat.model,
                                   trace=agent.trace_of(cand.neo_reference_id))
                if self._store.create(cand, dismissal, ProposalStatus.DISMISSED) is None:
                    unchanged += 1  # a concurrent run decided this pass first
        by_rules = sum(r.source == "rules" for r in reasons.values())
        source: ReasonSource = "agent" if agent and (agent.decisions or agent.skipped) else "rules"
        fallback = self._fallback_reason(chosen, use_llm, agent, by_rules)
        return AnalysisOutcome(
            len(candidates), created, updated, unchanged, source,
            self._chat.provider if source == "agent" and self._chat else None,
            self._chat.model if source == "agent" and self._chat else None,
            fallback is not None, fallback, agent.turns if agent else 0, skipped, written)

    def _investigate(self, chosen: list[Candidate], today: date, now: datetime | None) -> AgentOutcome:
        assert self._chat is not None and self._inspect is not None
        return Investigator(self._chat, self._inspect, self._past_decisions, today, now=now).run(chosen)

    def _past_decisions(self, limit: int) -> list[WatchlistProposal]:
        approved, _ = self._store.proposals(ProposalStatus.APPROVED, limit, 0)
        rejected, _ = self._store.proposals(ProposalStatus.REJECTED, limit, 0)
        decided = sorted(approved + rejected, key=lambda p: p.decided_at or p.updated_at, reverse=True)
        return decided[:limit]

    def _fallback_reason(self, chosen: list[Candidate], use_llm: bool, agent: AgentOutcome | None,
                         by_rules: int) -> str | None:
        """Why the rules decided some candidates although the agent was asked for; None if they didn't."""
        if not chosen or not use_llm:
            return None
        if self._chat is None or self._inspect is None:
            return self._chat_missing_reason
        if agent is None or by_rules == 0:
            return None
        why = agent.failure or "the agent did not decide them"
        if not agent.decisions and not agent.skipped:
            return why
        return f"{why}; the rules decided {by_rules} candidate(s)"

    # ------------------------------------------------------------------ decisions

    def proposals(self, status: ProposalStatus | None, limit: int, offset: int) -> tuple[list[WatchlistProposal], int]:
        return self._store.proposals(status, limit, offset)

    def approve(self, proposal_id: str, choice: ApprovalChoice, idempotency_key: str | None = None) -> ApprovalOutcome:
        claim = (IdempotencyClaim(APPROVE_SCOPE.format(proposal_id=proposal_id), idempotency_key, choice.fingerprint())
                 if idempotency_key else None)
        return self._store.approve(proposal_id, choice, claim)

    def reject(self, proposal_id: str) -> WatchlistProposal:
        return self._store.reject(proposal_id)
