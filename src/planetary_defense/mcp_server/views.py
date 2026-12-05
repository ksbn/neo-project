"""What the MCP tools return (ADR 0010): small, named, agent-shaped views over the domain.

Every view is a pydantic model, so each tool publishes an ``outputSchema`` and returns
``structuredContent``. The text the model reads is the same data as compact JSON with
empty fields left out (the SDK would pretty-print it, which costs tokens and says nothing).

``concise`` (the default) keeps what answers most questions; ``detailed`` adds what a
follow-up or a careful review needs (orbit elements, more passes, the agent's evidence).
Names travel with IDs everywhere, so the model never has to remember a bare number.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from planetary_defense.api.schemas import PriorityName, SeverityName, severity_name
from planetary_defense.domain.catalog import ObjectDetail, ObjectRow, WatchlistEntry
from planetary_defense.domain.models import AnomalyAlert, ApproachSummary
from planetary_defense.domain.proposals import WatchlistProposal
from planetary_defense.domain.units import au_to_ld, km_to_ld, pass_when

ResponseFormat = Literal["concise", "detailed"]


class View(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def text(self) -> str:
        """What the model reads: compact JSON without null or empty fields."""
        return self.model_dump_json(exclude_none=True, exclude_defaults=False)


def _km_m(km: float | None) -> float | None:
    return round(km * 1000, 1) if km is not None else None


class Pass(View):
    """One Earth (or other body) close approach."""

    date: date
    when: str | None = None  # "about 21 hours ago", "in about 310 days" (pass days assume 12:00 UTC)
    miss_distance_ld: float
    miss_distance_km: float
    relative_velocity_km_s: float
    orbiting_body: str | None = None  # only when it isn't Earth

    @classmethod
    def of(cls, a: ApproachSummary, now: datetime | None = None) -> Pass:
        return cls(date=a.close_approach_date, when=pass_when(a.close_approach_date, now) if now else None,
                   miss_distance_ld=round(km_to_ld(a.miss_distance_km), 3),
                   miss_distance_km=round(a.miss_distance_km),
                   relative_velocity_km_s=round(a.relative_velocity_km_s, 2),
                   orbiting_body=None if a.orbiting_body == "Earth" else a.orbiting_body)


class AlertView(View):
    severity: SeverityName
    rule: str
    message: str
    approach_date: date | None = None

    @classmethod
    def of(cls, a: AnomalyAlert) -> AlertView:
        return cls(severity=severity_name(a.severity), rule=a.rule, message=a.message,
                   approach_date=a.close_approach_date)


class ObjectItem(View):
    """One object in a list: who it is, its latest recorded pass, and how worrying that pass was."""

    neo_reference_id: str
    name: str
    potentially_hazardous: bool
    diameter_max_m: float | None = None
    latest_pass: Pass | None = None
    alert_level: SeverityName | None = None  # the worst alert raised for the latest pass
    watched: bool
    # detailed only
    sentry_object: bool | None = None
    absolute_magnitude_h: float | None = None
    diameter_min_m: float | None = None

    @classmethod
    def of(cls, r: ObjectRow, fmt: ResponseFormat, now: datetime | None = None) -> ObjectItem:
        detailed = fmt == "detailed"
        return cls(neo_reference_id=r.neo_reference_id, name=r.name, potentially_hazardous=r.is_potentially_hazardous,
                   diameter_max_m=_km_m(r.estimated_diameter_max_km),
                   latest_pass=Pass.of(r.latest_approach, now) if r.latest_approach else None,
                   alert_level=severity_name(r.alert_level) if r.alert_level is not None else None,
                   watched=r.watched,
                   sentry_object=r.is_sentry_object if detailed else None,
                   absolute_magnitude_h=r.absolute_magnitude_h if detailed else None,
                   diameter_min_m=_km_m(r.estimated_diameter_min_km) if detailed else None)


class NextStep(View):
    """A read-only call the agent can make as is (write tools are never suggested: they are the user's call)."""

    tool: str
    args: dict[str, Any]
    why: str


class Page(View):
    total: int
    returned: int
    next_offset: int | None = None
    hint: str | None = None
    next_steps: list[NextStep] | None = None


class ObjectList(Page):
    data_as_of: datetime | None = None  # when the pipeline last succeeded: how fresh these passes are
    items: list[ObjectItem]


class WatchView(View):
    """How an object is watched."""

    neo_reference_id: str
    name: str
    priority: PriorityName
    alert_threshold_ld: float | None = None
    note: str | None = None
    tags: list[str] = []
    watched_since: date
    from_proposal: bool  # added by approving a Watchlist Analyst proposal

    @classmethod
    def of(cls, e: WatchlistEntry) -> WatchView:
        return cls(neo_reference_id=e.neo_reference_id, name=e.name, priority=e.priority.value,
                   alert_threshold_ld=e.alert_threshold_ld, note=e.note, tags=list(e.tags),
                   watched_since=e.created_at.astimezone(UTC).date(), from_proposal=e.proposal_id is not None)


class WatchlistView(Page):
    items: list[WatchView]


class OrbitView(View):
    cached: bool
    orbit_class: str | None = None
    moid_ld: float | None = None  # minimum orbit intersection distance with Earth: how close the orbits come
    fetched_at: datetime | None = None
    # detailed only
    semi_major_axis_au: float | None = None
    eccentricity: float | None = None
    inclination_deg: float | None = None
    upcoming_passes_listed: int | None = None


class ObjectReport(View):
    """Everything worth knowing about one object."""

    object: ObjectItem
    next_predicted_pass: Pass | None = None
    orbit: OrbitView
    alerts: list[AlertView]
    alerts_total: int
    recent_passes: list[Pass]
    recent_passes_total: int  # recorded passes stored (up to 50 are read)
    watch: WatchView | None = None
    data_as_of: datetime | None = None
    nasa_jpl_url: str | None = None
    hint: str | None = None

    @classmethod
    def of(cls, d: ObjectDetail, today: date, fmt: ResponseFormat, now: datetime | None = None) -> ObjectReport:
        detailed = fmt == "detailed"
        o = d.orbit
        orbit = OrbitView(cached=o is not None)
        if o is not None:
            orbit = OrbitView(
                cached=True, orbit_class=o.orbit.orbit_class,
                moid_ld=round(au_to_ld(o.orbit.moid_au), 2) if o.orbit.moid_au is not None else None,
                fetched_at=o.fetched_at.astimezone(UTC),
                semi_major_axis_au=o.orbit.elements.semi_major_axis_au if detailed else None,
                eccentricity=o.orbit.elements.eccentricity if detailed else None,
                inclination_deg=o.orbit.elements.inclination_deg if detailed else None,
                upcoming_passes_listed=(sum(1 for a in o.orbit.approaches or () if a.close_approach_date >= today)
                                        if detailed else None))
        upcoming = o.orbit.next_approach(today) if o is not None else None
        alerts = d.alerts[: 20 if detailed else 3]
        history = d.approach_history[: 20 if detailed else 3]
        hint = None
        if o is None:
            hint = "No orbit is cached for this object, so its future passes are unknown here."
        return cls(object=ObjectItem.of(d.row, fmt, now),
                   next_predicted_pass=Pass.of(upcoming, now) if upcoming else None,
                   orbit=orbit, alerts=[AlertView.of(a) for a in alerts], alerts_total=len(d.alerts),
                   recent_passes=[Pass.of(a, now) for a in history], recent_passes_total=len(d.approach_history),
                   watch=WatchView.of(d.watch) if d.watch else None,
                   nasa_jpl_url=d.nasa_jpl_url if detailed else None, hint=hint)


class UpcomingItem(View):
    neo_reference_id: str
    name: str
    potentially_hazardous: bool
    diameter_max_m: float | None = None
    days_from_today: int
    predicted_pass: Pass
    predicted_alert: AlertView | None = None  # the rules' verdict on this pass, if it raises one


class UpcomingList(Page):
    within_days: int
    data_as_of: datetime | None = None
    items: list[UpcomingItem]
    covers: str = "objects whose orbit is cached; others' future passes are unknown here"


class ProposalItem(View):
    """A Watchlist Analyst proposal: watch a new object, or change how a watched one is watched (update)."""

    proposal_id: str
    neo_reference_id: str
    name: str
    kind: Literal["watch", "update"]
    status: Literal["pending", "approved", "rejected", "dismissed"]
    reason: str
    suggested_priority: PriorityName | None = None
    suggested_alert_threshold_ld: float | None = None
    current_priority: PriorityName | None = None  # updates only: how it is watched now
    current_alert_threshold_ld: float | None = None
    pass_date: date
    pass_when: str | None = None
    pass_kind: Literal["recorded", "predicted"]
    miss_distance_ld: float
    alert_level: SeverityName | None = None
    triggers: list[str]
    decided_by: Literal["agent", "llm", "rules"]
    model: str | None = None
    created_at: datetime
    # detailed only
    evidence: list[dict[str, Any]] | None = None  # the agent's investigation steps
    decided_at: datetime | None = None

    @classmethod
    def of(cls, p: WatchlistProposal, fmt: ResponseFormat, now: datetime | None = None) -> ProposalItem:
        m = p.metrics
        detailed = fmt == "detailed"
        return cls(proposal_id=p.id, neo_reference_id=p.neo_reference_id, name=p.name, kind=p.kind,
                   status=p.status.value, reason=p.reason, suggested_priority=p.suggested_priority,
                   suggested_alert_threshold_ld=p.suggested_alert_threshold_ld,
                   current_priority=p.current.priority if p.current else None,
                   current_alert_threshold_ld=p.current.alert_threshold_ld if p.current else None,
                   pass_date=m["approach_date"],
                   pass_when=pass_when(date.fromisoformat(m["approach_date"]), now) if now else None,
                   pass_kind=m["approach_kind"],
                   miss_distance_ld=round(float(m["miss_distance_ld"]), 3), alert_level=m.get("alert_level"),
                   triggers=list(m.get("triggers", [])), decided_by=p.source, model=p.model,
                   created_at=p.created_at.astimezone(UTC),
                   evidence=[{k: v for k, v in step.items() if k != "arguments"} for step in p.trace[:20]]
                   if detailed else None,
                   decided_at=p.decided_at.astimezone(UTC) if detailed and p.decided_at else None)


class ProposalList(Page):
    status: str
    items: list[ProposalItem]


class SkippedItem(View):
    neo_reference_id: str
    name: str
    reason: str


class AnalysisView(View):
    candidates: int
    created: int
    updated: int
    unchanged: int
    decided_by: Literal["agent", "llm", "rules"]
    model: str | None = None
    fallback_reason: str | None = None  # why the rules decided some or all instead of the agent
    skipped: list[SkippedItem]
    proposals: list[ProposalItem]
    hint: str | None = None


class Freshness(View):
    last_success_at: datetime | None = None
    hours_since_success: float | None = None
    last_run_status: str | None = None
    last_run_error: str | None = None
    latest_pass_date: date | None = None


class Closest(View):
    neo_reference_id: str
    name: str
    latest_pass: Pass


class PendingBrief(View):
    proposal_id: str
    name: str
    kind: Literal["watch", "update"]
    suggested_priority: PriorityName | None = None


class SituationReport(View):
    """The state of the sky and of the operator's work, in one call."""

    today: date
    data: Freshness
    objects_total: int
    potentially_hazardous: int
    watched: int
    objects_by_alert_level: dict[str, int]  # by the worst alert on each object's latest pass
    closest_latest_pass: Closest | None = None
    alerted_passes_next_30_days: list[UpcomingItem]
    upcoming_covers: str = "objects whose orbit is cached only; an empty list doesn't mean nothing is coming"
    pending_proposals: int
    pending_preview: list[PendingBrief]
    hints: list[str]
    next_steps: list[NextStep] | None = None


class WriteResult(View):
    """What a change did."""

    outcome: str
    entry: WatchView | None = None
    proposal: ProposalItem | None = None
