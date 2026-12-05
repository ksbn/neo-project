"""ASTRAEA's MCP server (ADR 0010): the same use cases as the REST API, shaped for LLM agents.

Built for agents rather than mirrored from the endpoints:

* **Few, workflow-sized tools.** ``get_situation_report`` answers "what's going on?" in one call
  (totals, data freshness, alerted passes ahead, pending proposals); ``get_object`` takes a name
  or an ID and returns everything about the object.
* **Names, not just IDs**, everywhere; ``response_format`` = ``concise`` (default) or ``detailed``;
  small default pages with ``next_offset`` and a ``hint`` saying how to narrow or continue.
* **Errors that say what to do next** (``ToolError``: the model reads them); driver or connection
  text never reaches the model.
* **Honest annotations.** Reads are ``readOnlyHint``; ``watch_object`` and the proposal decisions
  change the operator's watchlist, ``approve_proposal`` may overwrite how an object is watched
  (``destructiveHint``), and ``run_watchlist_analyst`` may call an outside LLM (``openWorldHint``).
  With ``allow_writes=False`` the write tools are not offered at all.

Transport-free: :mod:`planetary_defense.mcp_server.main` serves it over stdio, and the API mounts it
at ``/mcp`` over Streamable HTTP (:mod:`planetary_defense.mcp_server.http`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Final

import psycopg
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StringConstraints

from planetary_defense.api.schemas import PriorityName, SeverityName, severity_name
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.ports import ChatClient
from planetary_defense.application.upcoming import score_upcoming
from planetary_defense.application.watchlist_analyst import WatchlistAnalyst
from planetary_defense.domain.anomaly_rules import AlertThresholds, Rule, default_rules
from planetary_defense.domain.catalog import ObjectQuery, Priority, SortKey, WatchRequest
from planetary_defense.domain.errors import (
    AlreadyWatched,
    IdempotencyKeyReused,
    InvalidTransition,
    LlmUnavailable,
    NeoError,
    NotFound,
    StorageError,
    UnknownObject,
)
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import ApprovalChoice, ProposalCriteria, ProposalStatus
from planetary_defense.mcp_server import views as v
from planetary_defense.mcp_server.views import ResponseFormat

ConnectionFactory = Callable[[], AbstractContextManager[psycopg.Connection]]

NAME: Final = "astraea"
INSTRUCTIONS: Final = """\
ASTRAEA tracks near-Earth asteroids from NASA's NeoWs feed for a planetary-defense operator. Start with \
get_situation_report. Distances are in lunar distances (LD; 1 LD = 384,400 km, the Earth-Moon distance). Alert \
levels, lowest to highest: info, watch, warning, critical. Name an object by its name ("Apophis", "2024 YR4") or \
NASA reference ID.

The watchlist is the operator's: change it (watch_object, approve_proposal, reject_proposal) only when the user \
asks. run_watchlist_analyst proposes objects to watch; nothing is watched until a proposal is approved. Data covers \
what the pipeline has ingested (see data.last_success_at); future passes are known only for objects whose orbit \
is cached. Say so when it matters instead of guessing.\
"""

READ: Final = ToolAnnotations(read_only_hint=True, open_world_hint=False)
MAX_PAGE: Final = 50
Format = Annotated[ResponseFormat, Field(description='"concise" (default) answers most questions; "detailed" adds '
                                                     "orbit elements, more passes and the agent's evidence.")]
Offset = Annotated[int, Field(ge=0, description="Skip this many results; use next_offset from a previous call.")]
Tag = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,23}$")]
Tags = Annotated[list[Tag], Field(max_length=5, description='Up to 5 lowercase labels, e.g. ["close-pass", "pha"].')]
Threshold = Annotated[float, Field(gt=0, le=100, description="Alert when a pass comes closer than this, in LD.")]
Note = Annotated[str, Field(max_length=500)]
ProposalId = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F-]{36}$"),
                       Field(description="proposal_id from list_watchlist_proposals or get_situation_report.")]
ObjectRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
                      Field(description='A name or part of one ("Apophis", "2024 YR4") or a NASA reference ID '
                                        '("2099942").')]


@dataclass(frozen=True)
class Backend:
    """What the tools read and write, opened per call (one database connection each)."""

    open_connection: ConnectionFactory
    today: Callable[[], date] = date.today
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    thresholds: AlertThresholds | None = None
    llm: ChatClient | None = None
    llm_missing_reason: str = "no LLM provider is configured"

    @property
    def rules(self) -> tuple[Rule, ...]:
        return tuple(default_rules(self.thresholds))

    @contextmanager
    def open(self) -> Iterator[_Session]:
        from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
        from planetary_defense.infrastructure.proposal_repository import ProposalRepository
        from planetary_defense.infrastructure.repository import (
            AsteroidRepository,
            IngestionRunRepository,
            OrbitRepository,
        )

        with self.open_connection() as conn:
            objects, orbits = ObjectRepository(conn), OrbitRepository(conn)
            catalog = CatalogService(objects, AsteroidRepository(conn), orbits, WatchlistRepository(conn))
            criteria = ProposalCriteria.from_thresholds(self.thresholds or AlertThresholds())
            analyst = WatchlistAnalyst(objects, orbits, ProposalRepository(conn), self.rules, criteria,
                                       inspect=catalog.get_object, chat=self.llm,
                                       chat_missing_reason=self.llm_missing_reason)
            yield _Session(catalog, analyst, IngestionRunRepository(conn), orbits)


@dataclass(frozen=True)
class _Session:
    catalog: CatalogService
    analyst: WatchlistAnalyst
    runs: Any  # RunReader
    upcoming: Any  # UpcomingReader


# --------------------------------------------------------------------------- helpers


def _result(view: v.View) -> CallToolResult:
    """Compact text for the model, the full object for clients that read structuredContent."""
    return CallToolResult(content=[TextContent(type="text", text=view.text())],
                          structured_content=view.model_dump(mode="json"))


@contextmanager
def _errors() -> Iterator[None]:
    """Project errors as messages the model can act on; never the database driver's text."""
    try:
        yield
    except ToolError:
        raise
    except NotFound as exc:
        raise ToolError(f"{exc} Find it with search_objects (by name) first.") from exc
    except UnknownObject as exc:
        raise ToolError(f"{exc} Only objects already ingested can be watched; find them with search_objects.") \
            from exc
    except AlreadyWatched as exc:
        raise ToolError(f"{exc} Its settings change only through an update proposal: run run_watchlist_analyst, "
                        "or tell the user to edit it in the dashboard.") from exc
    except InvalidTransition as exc:
        raise ToolError(f"{exc} Check its status with list_watchlist_proposals.") from exc
    except IdempotencyKeyReused as exc:
        raise ToolError(str(exc)) from exc
    except LlmUnavailable as exc:
        raise ToolError(f"The LLM provider is unavailable ({exc}); retry with use_llm=false for rule-based "
                        "proposals.") from exc
    except StorageError as exc:
        raise ToolError("ASTRAEA's database is unavailable right now. Retry in a minute; if it persists, tell the "
                        "user.") from exc
    except ValueError as exc:
        raise ToolError(f"Invalid arguments: {exc}") from exc
    except NeoError as exc:
        raise ToolError(f"This data is unavailable right now ({type(exc).__name__}).") from exc


def _resolve(catalog: CatalogService, ref: str) -> str:
    """A NASA reference ID for a name or ID; ambiguity is an error that lists the choices.

    A number is an ID if an object has it, else part of a name (designations contain years: "2026").
    """
    if ref.isdigit():
        try:
            catalog.get_object(ref)
            return ref
        except NotFound:
            pass
    page = catalog.list_objects(ObjectQuery(q=ref, sort="name", limit=6))
    rows = page.rows
    if not rows:
        raise ToolError(f'No stored object has the ID "{ref}" or a name containing it. Try a shorter part of the '
                        'name (e.g. the designation "2024 YR4"), or search_objects with filters.')
    if len(rows) == 1:
        return rows[0].neo_reference_id
    wanted = ref.casefold()
    exact = [r for r in rows if wanted in {r.name.casefold(), r.name.casefold().strip("()"),
                                            r.name.split("(")[0].strip().casefold()}]
    if len(exact) == 1:
        return exact[0].neo_reference_id
    choices = "; ".join(f"{r.name} = {r.neo_reference_id}" for r in rows[:5])
    more = f" (and {page.total - 5} more)" if page.total > 5 else ""
    raise ToolError(f'"{ref}" matches {page.total} objects: {choices}{more}. Call again with one '
                    "neo_reference_id.")


def _next(total: int, offset: int, returned: int) -> int | None:
    return offset + returned if offset + returned < total else None


def _upcoming(session: _Session, rules: tuple[Rule, ...], today: date, within_days: int,
              min_severity: Severity | None) -> list[v.UpcomingItem]:
    passes = session.upcoming.upcoming_approaches(today, today + timedelta(days=within_days), 2000)
    worst: dict[tuple[str, date], Any] = {}
    for alert in score_upcoming(passes, rules):
        if alert.close_approach_date is None:
            continue
        key = (alert.neo_reference_id, alert.close_approach_date)
        if key not in worst or alert.severity > worst[key].severity:
            worst[key] = alert
    items = []
    for p in passes:
        alert = worst.get((p.neo_reference_id, p.approach.close_approach_date))
        if min_severity is not None and (alert is None or alert.severity < min_severity):
            continue
        items.append(v.UpcomingItem(
            neo_reference_id=p.neo_reference_id, name=p.name, potentially_hazardous=p.is_potentially_hazardous,
            diameter_max_m=round(p.estimated_diameter_max_km * 1000, 1) if p.estimated_diameter_max_km else None,
            days_from_today=(p.approach.close_approach_date - today).days, predicted_pass=v.Pass.of(p.approach),
            predicted_alert=v.AlertView.of(alert) if alert is not None else None))
    return items


def _severity(name: SeverityName | None) -> Severity | None:
    return Severity[name.upper()] if name else None


# --------------------------------------------------------------------------- the server


def build_server(backend: Backend, *, allow_writes: bool = True) -> MCPServer:
    """The MCP server over ``backend``; without ``allow_writes`` only the read tools exist."""
    from planetary_defense.infrastructure.telemetry import _version

    mcp = MCPServer(NAME, title="ASTRAEA Planetary Defense", instructions=INSTRUCTIONS, version=_version(),
                    website_url="https://github.com/ksbn/neo-project")

    # ------------------------------------------------------------------ reads

    @mcp.tool(title="Situation report", annotations=READ)
    def get_situation_report() -> Annotated[CallToolResult, v.SituationReport]:
        """Start here. The state of near-Earth objects and of the operator's work in one call: how fresh the data
        is, totals, objects per alert level, the closest recent pass, alerted passes predicted in the next 30
        days, and pending Watchlist Analyst proposals. Use the other tools to dig into what it shows."""
        today = backend.today()
        with _errors(), backend.open() as s:
            summary = s.catalog.summary(today)
            status = s.runs.pipeline_status()
            pending, pending_total = s.analyst.proposals(ProposalStatus.PENDING, 3, 0)
            ahead = _upcoming(s, backend.rules, today, 30, Severity.WATCH)
        last_ok, run = status.last_success_at, status.last_run
        hours = round((backend.clock() - last_ok).total_seconds() / 3600, 1) if last_ok else None
        hints = []
        if hours is None or hours > 36:
            hints.append("The data may be stale: the pipeline has not succeeded in the last 36 hours.")
        if pending_total:
            hints.append("Review pending proposals with list_watchlist_proposals; approve or reject only if the "
                         "user asks.")
        if ahead:
            hints.append("Inspect an alerted pass with get_object, or see more with list_upcoming_passes.")
        closest = summary.closest
        report = v.SituationReport(
            today=today,
            data=v.Freshness(last_success_at=last_ok.astimezone(UTC) if last_ok else None, hours_since_success=hours,
                             last_run_status=run.status.value if run else None,
                             last_run_error=run.error_message if run and run.error_message else None,
                             latest_pass_date=summary.latest_approach_date),
            objects_total=summary.total_objects, potentially_hazardous=summary.hazardous_objects,
            watched=summary.watched_objects,
            objects_by_alert_level={severity_name(k): n for k, n in sorted(summary.alert_counts.items())},
            closest_latest_pass=v.Closest(neo_reference_id=closest[0], name=closest[1],
                                          latest_pass=v.Pass.of(closest[2])) if closest else None,
            alerted_passes_next_30_days=ahead[:5], pending_proposals=pending_total,
            pending_preview=[v.PendingBrief(proposal_id=p.id, name=p.name, kind=p.kind,
                                            suggested_priority=p.suggested_priority) for p in pending],
            hints=hints)
        return _result(report)

    @mcp.tool(title="Search objects", annotations=READ)
    def search_objects(
        name_contains: Annotated[str | None, Field(max_length=100, description="Part of the name or designation, "
                                                   'e.g. "Apophis" or "2024 YR4".')] = None,
        min_alert_level: Annotated[SeverityName | None, Field(description="Only objects whose latest pass raised at "
                                                          "least this alert level.")] = None,
        potentially_hazardous: Annotated[bool | None, Field(description="Only NASA-classified potentially hazardous "
                                                            "objects (true) or only others (false).")] = None,
        max_miss_distance_ld: Annotated[float | None, Field(gt=0, description="Only objects whose latest pass came "
                                                            "at least this close, in LD.")] = None,
        passed_from: Annotated[date | None, Field(description="Latest pass on or after (YYYY-MM-DD).")] = None,
        passed_to: Annotated[date | None, Field(description="Latest pass on or before (YYYY-MM-DD).")] = None,
        watched: Annotated[bool | None, Field(description="Only watched (true) or unwatched (false).")] = None,
        sort: Annotated[SortKey, Field(description='"-approach_date" newest pass first (default), "distance" closest '
                                       'first, "-velocity" fastest, "-diameter" largest, "name".')] = "-approach_date",
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 10,
        offset: Offset = 0,
        response_format: Format = "concise",
    ) -> Annotated[CallToolResult, v.ObjectList]:
        """Find stored near-Earth objects by name and filters (combined with AND). Each result has its latest
        recorded pass, the worst alert raised for it, and whether it is watched. Prefer filters to paging through
        everything; for one object's full picture use get_object."""
        with _errors(), backend.open() as s:
            page = s.catalog.list_objects(ObjectQuery(
                q=name_contains.strip() if name_contains and name_contains.strip() else None,
                hazardous=potentially_hazardous, max_distance_ld=max_miss_distance_ld,
                min_severity=_severity(min_alert_level), approach_from=passed_from, approach_to=passed_to,
                watched=watched, sort=sort, limit=limit, offset=offset))
        items = [v.ObjectItem.of(r, response_format) for r in page.rows]
        nxt = _next(page.total, offset, len(items))
        hint = None
        if not items:
            hint = "Nothing matched. Loosen a filter, or check the spelling of name_contains."
        elif nxt is not None and page.total > 3 * limit:
            hint = f"{page.total} match. Narrow with a filter rather than paging, or continue with offset={nxt}."
        return _result(v.ObjectList(total=page.total, returned=len(items), next_offset=nxt, hint=hint, items=items))

    @mcp.tool(title="Get object", annotations=READ)
    def get_object(object: ObjectRef, response_format: Format = "concise") -> Annotated[CallToolResult,
                                                                                          v.ObjectReport]:
        """Everything about one object, by name or NASA reference ID: size and hazard class, its latest and recent
        recorded passes, the next pass NASA/JPL predicts, its alerts, its orbit (MOID = how close its orbit comes
        to Earth's) and how it is watched. A name matching several objects returns the choices."""
        with _errors(), backend.open() as s:
            ref = _resolve(s.catalog, object)
            detail = s.catalog.get_object(ref)
        return _result(v.ObjectReport.of(detail, backend.today(), response_format))

    @mcp.tool(title="Upcoming passes", annotations=READ)
    def list_upcoming_passes(
        within_days: Annotated[int, Field(ge=1, le=3653, description="How far ahead to look (max 10 years).")] = 30,
        min_alert_level: Annotated[SeverityName | None, Field(description="Only passes the anomaly rules would flag "
                                                          'at least this high, e.g. "watch".')] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 10,
        offset: Offset = 0,
    ) -> Annotated[CallToolResult, v.UpcomingList]:
        """Earth passes NASA/JPL predicts from today on, soonest first, each scored by the same anomaly rules as
        recorded passes, so a close or hazardous pass is flagged in advance. Covers only objects whose orbit is
        cached (orbits are cached when an object is inspected or its trajectory drawn)."""
        today = backend.today()
        with _errors(), backend.open() as s:
            items = _upcoming(s, backend.rules, today, within_days, _severity(min_alert_level))
        page = items[offset:offset + limit]
        nxt = _next(len(items), offset, len(page))
        hint = (f"{len(items)} passes; continue with offset={nxt} or raise min_alert_level." if nxt is not None
                else None)
        return _result(v.UpcomingList(total=len(items), returned=len(page), next_offset=nxt, hint=hint,
                                      within_days=within_days, items=page))

    @mcp.tool(title="Watchlist", annotations=READ)
    def get_watchlist(limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 25,
                      offset: Offset = 0) -> Annotated[CallToolResult, v.WatchlistView]:
        """The objects the operator watches, newest first: priority, alert threshold (LD), note, tags, and whether
        it came from an approved proposal. For an object's current state use get_object."""
        with _errors(), backend.open() as s:
            page = s.catalog.list_watchlist(limit, offset)
        items = [v.WatchView.of(e) for e in page.entries]
        return _result(v.WatchlistView(total=page.total, returned=len(items),
                                       next_offset=_next(page.total, offset, len(items)), items=items))

    @mcp.tool(title="Watchlist proposals", annotations=READ)
    def list_watchlist_proposals(
        status: Annotated[ProposalStatus, Field(description='"pending" awaits the operator (default); "dismissed" = '
                                                "the agent judged it not worth watching; also approved, rejected."
                                                )] = ProposalStatus.PENDING,
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 10,
        offset: Offset = 0,
        response_format: Format = "concise",
    ) -> Annotated[CallToolResult, v.ProposalList]:
        """The Watchlist Analyst's proposals, newest first: watch a new object ("watch") or change how a watched
        one is watched ("update"), with the reason, the pass behind it, and who decided (agent or rules).
        "detailed" adds the agent's evidence."""
        with _errors(), backend.open() as s:
            found, total = s.analyst.proposals(status, limit, offset)
        items = [v.ProposalItem.of(p, response_format) for p in found]
        hint = None
        if not items and status is ProposalStatus.PENDING and offset == 0:
            hint = "Nothing pending. run_watchlist_analyst looks for new candidates (if the user wants that)."
        return _result(v.ProposalList(total=total, returned=len(items), next_offset=_next(total, offset, len(items)),
                                      hint=hint, status=status.value, items=items))

    # ------------------------------------------------------------------ prompts (slash commands in most clients)

    @mcp.prompt(title="Daily briefing")
    def daily_briefing() -> str:
        """A short briefing on near-Earth objects for the operator."""
        return ("Write today's planetary-defense briefing from ASTRAEA. Call get_situation_report first; then "
                "get_object for anything alerted, unusually close, or pending. Lead with what needs attention, give "
                "distances in LD and km, say how fresh the data is, and keep it under 200 words. Change nothing.")

    @mcp.prompt(title="Review proposals")
    def review_proposals() -> str:
        """Go through pending Watchlist Analyst proposals with the operator."""
        return ("List the pending Watchlist Analyst proposals (list_watchlist_proposals, detailed). For each, check "
                "the object with get_object and recommend approve or reject with one sentence why. Do not approve "
                "or reject anything until I confirm each one.")

    if not allow_writes:
        return mcp

    # ------------------------------------------------------------------ writes

    @mcp.tool(title="Watch an object",
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                          open_world_hint=False))
    def watch_object(
        object: ObjectRef,
        priority: Annotated[PriorityName, Field(description="low, medium, high or critical.")],
        alert_threshold_ld: Threshold | None = None,
        note: Note | None = None,
        tags: Tags | None = None,
    ) -> Annotated[CallToolResult, v.WriteResult]:
        """Add a stored object to the operator's watchlist. Only when the user asks to watch it. An object already
        watched is an error (its settings change through an update proposal)."""
        with _errors(), backend.open() as s:
            ref = _resolve(s.catalog, object)
            result = s.catalog.watch(WatchRequest(ref, Priority(priority), alert_threshold_ld, note,
                                                  tuple(tags or ())))
        return _result(v.WriteResult(outcome="watched", entry=v.WatchView.of(result.entry)))

    @mcp.tool(title="Run the Watchlist Analyst",
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                          open_world_hint=True))
    def run_watchlist_analyst(
        max_proposals: Annotated[int, Field(ge=1, le=20, description="Investigate at most this many candidates.")
                                 ] = 5,
        horizon_days: Annotated[int, Field(ge=1, le=3653, description="Consider predicted passes this far ahead.")
                                ] = 365,
        use_llm: Annotated[bool, Field(description="Let the investigation agent (an LLM) decide; false = the "
                                       "deterministic rules only.")] = True,
    ) -> Annotated[CallToolResult, v.AnalysisView]:
        """Look for objects worth watching (close, fast, large or hazardous passes) and store proposals for the
        operator: "watch" for new objects, "update" for watched objects whose newest pass is more urgent. It never
        changes the watchlist itself. Passes already proposed are not proposed again, so re-running is safe. Can
        take up to a minute when the LLM investigates."""
        with _errors(), backend.open() as s:
            out = s.analyst.analyze(backend.today(), max_proposals=max_proposals, horizon_days=horizon_days,
                                    use_llm=use_llm)
        hint = ("Show the user the proposals; approve or reject only on their word." if out.proposals
                else "No new proposals: every candidate pass was already decided.")
        return _result(v.AnalysisView(
            candidates=out.candidates, created=out.created, updated=out.updated, unchanged=out.unchanged,
            decided_by=out.source, model=out.model, fallback_reason=out.fallback_reason if out.fallback_used else None,
            skipped=[v.SkippedItem(neo_reference_id=x.neo_reference_id, name=x.name, reason=x.reason)
                     for x in out.skipped],
            proposals=[v.ProposalItem.of(p, "concise") for p in out.proposals], hint=hint))

    @mcp.tool(title="Approve a proposal",
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                                          open_world_hint=False))
    def approve_proposal(
        proposal_id: ProposalId,
        priority: Annotated[PriorityName | None, Field(description="Default: medium for a new entry, the suggested "
                                                       "priority for an update.")] = None,
        alert_threshold_ld: Threshold | None = None,
        note: Note | None = None,
        tags: Tags | None = None,
    ) -> Annotated[CallToolResult, v.WriteResult]:
        """Approve a pending (or dismissed) proposal: a "watch" proposal adds the object to the watchlist, an
        "update" proposal overwrites how the watched object is watched. Only on the user's explicit decision.
        Approving twice is safe."""
        with _errors(), backend.open() as s:
            out = s.analyst.approve(proposal_id.lower(), ApprovalChoice(priority, alert_threshold_ld, note,
                                                                        tuple(tags or ())))
        return _result(v.WriteResult(outcome="watched" if out.created else "watchlist entry updated or already set",
                                     entry=v.WatchView.of(out.entry)))

    @mcp.tool(title="Reject a proposal",
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                          open_world_hint=False))
    def reject_proposal(proposal_id: ProposalId) -> Annotated[CallToolResult, v.WriteResult]:
        """Reject a pending or dismissed proposal; the watchlist is not changed and the same pass is not proposed
        again. Only on the user's explicit decision."""
        with _errors(), backend.open() as s:
            rejected = s.analyst.reject(proposal_id.lower())
        return _result(v.WriteResult(outcome="rejected", proposal=v.ProposalItem.of(rejected, "concise")))

    return mcp
