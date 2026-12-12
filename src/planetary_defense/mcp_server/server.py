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

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Final, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field, StringConstraints

from planetary_defense.api.schemas import PriorityName, SeverityName, severity_name
from planetary_defense.application import metrics as telemetry
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.ports import UpcomingReader
from planetary_defense.application.upcoming import score_upcoming
from planetary_defense.domain.anomaly_rules import Rule
from planetary_defense.domain.catalog import ObjectQuery, Priority, SortKey, WatchRequest
from planetary_defense.domain.models import Severity
from planetary_defense.domain.proposals import ApprovalChoice, ProposalStatus
from planetary_defense.mcp_server import views as v
from planetary_defense.mcp_server.backend import Backend
from planetary_defense.mcp_server.errors import AgentError, as_result, classify, from_domain
from planetary_defense.mcp_server.views import ResponseFormat

logger = logging.getLogger(__name__)

NAME: Final = "astraea"
INSTRUCTIONS: Final = """\
ASTRAEA tracks near-Earth asteroids from NASA's NeoWs feed for a planetary-defense operator. Start with \
get_situation_report. Distances are in lunar distances (LD; 1 LD = 384,400 km, the Earth-Moon distance). Alert \
levels, lowest to highest: info, watch, warning, critical. Name an object by its name ("Apophis", "2024 YR4") or \
NASA reference ID.

The watchlist is the operator's: change it (watch_object, approve_proposal, reject_proposal) only when the user \
asks. run_watchlist_analyst proposes objects to watch; nothing is watched until a proposal is approved. Data covers \
what the pipeline has ingested (see data.last_success_at); future passes are known only for objects whose orbit \
is cached. Pass dates are days only; "when" assumes 12:00 UTC (right to about 12 hours). Say so when it \
matters instead of guessing. A failed call returns {"error": {code, message, fix, retryable}}: follow fix, and \
call again unchanged only if retryable.\
"""

READ: Final = ToolAnnotations(read_only_hint=True, open_world_hint=False)
SortName = Literal["newest_pass", "oldest_pass", "closest", "farthest", "fastest", "slowest", "largest", "name"]
#: Plain words for agents, mapped to the catalog's sort keys (the REST API keeps its own).
SORTS: Final[dict[str, SortKey]] = {
    "newest_pass": "-approach_date", "oldest_pass": "approach_date", "closest": "distance", "farthest": "-distance",
    "fastest": "-velocity", "slowest": "velocity", "largest": "-diameter", "name": "name"}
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


# --------------------------------------------------------------------------- helpers


def _result(view: v.View) -> CallToolResult:
    """Compact text for the model, the full object for clients that read structuredContent."""
    return CallToolResult(content=[TextContent(type="text", text=view.text())],
                          structured_content=view.model_dump(mode="json"))


@contextmanager
def _errors() -> Iterator[None]:
    """Project errors as structured agent errors (errors.from_domain); never the database driver's text."""
    try:
        yield
    except ToolError:
        raise
    except Exception as exc:
        mapped = from_domain(exc)
        if mapped is None:
            raise
        raise mapped from exc


class AstraeaServer(MCPServer):
    """The SDK's server with one error shape: every failed call becomes an ``{"error": {...}}`` result."""

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            result = await super().call_tool(name, arguments, context)
        except MCPError:
            raise
        except Exception as exc:
            body = classify(exc, name, sorted(t.name for t in await self.list_tools()))
            if body.code == "INVALID_ARGUMENTS":
                logger.info("MCP tool %s rejected arguments: %s", name, body.field)
            else:
                logger.info("MCP tool %s failed: %s", name, body.code)
            telemetry.MCP_TOOL_CALLS.add(1, {"tool": name if body.code != "UNKNOWN_TOOL" else "unknown",
                                             "outcome": body.code})
            return as_result(body)
        telemetry.MCP_TOOL_CALLS.add(1, {"tool": name, "outcome": "ok"})
        return result


def _resolve(catalog: CatalogService, ref: str) -> str:
    """A NASA reference ID for a name or ID; ambiguity is an error that lists the choices.

    A number is an ID if an object has it, else part of a name (designations contain years: "2026").
    """
    if ref.isdigit() and catalog.exists(ref):
        return ref
    page = catalog.list_objects(ObjectQuery(q=ref, sort="name", limit=6))
    rows = page.rows
    if not rows:
        raise AgentError("NOT_FOUND", f'No stored object has the ID "{ref}" or a name containing it.',
                         'Try a shorter part of the name (e.g. the designation "2024 YR4"), or search_objects with '
                         "filters.", field="object")
    if len(rows) == 1:
        return rows[0].neo_reference_id
    wanted = ref.casefold()
    exact = [r for r in rows if wanted in {r.name.casefold(), r.name.casefold().strip("()"),
                                            r.name.split("(")[0].strip().casefold()}]
    if len(exact) == 1:
        return exact[0].neo_reference_id
    more = f" (showing 5 of {page.total})" if page.total > 5 else ""
    raise AgentError("AMBIGUOUS_OBJECT", f'"{ref}" matches {page.total} objects{more}.',
                     "Call again with one of the choices' neo_reference_id (the number after the name).",
                     field="object", choices=[f"{r.name} = {r.neo_reference_id}" for r in rows[:5]])


def _next(total: int, offset: int, returned: int) -> int | None:
    return offset + returned if offset + returned < total else None


def _args(**given: Any) -> dict[str, Any]:
    """The arguments worth repeating in a next step: set ones, minus defaults (pass ``(value, default)``)."""
    out = {}
    for name, value in given.items():
        if isinstance(value, tuple):
            value, default = value
            if value == default:
                continue
        if value is not None:
            out[name] = value.isoformat() if isinstance(value, date) else value
    return out


def _more(tool: str, args: dict[str, Any], next_offset: int | None) -> list[v.NextStep] | None:
    """The call for the next page, ready to make as is."""
    if next_offset is None:
        return None
    return [v.NextStep(tool=tool, args={**args, "offset": next_offset}, why="the next page")]


def _upcoming(reader: UpcomingReader, rules: tuple[Rule, ...], today: date, within_days: int,
              min_severity: Severity | None, now: datetime) -> list[v.UpcomingItem]:
    passes = reader.upcoming_approaches(today, today + timedelta(days=within_days), 2000)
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
            days_from_today=(p.approach.close_approach_date - today).days,
            predicted_pass=v.Pass.of(p.approach, now),
            predicted_alert=v.AlertView.of(alert) if alert is not None else None))
    return items


def _severity(name: SeverityName | None) -> Severity | None:
    return Severity[name.upper()] if name else None


# --------------------------------------------------------------------------- the server


def build_server(backend: Backend, *, allow_writes: bool = True, oauth: Any = None) -> MCPServer:
    """The MCP server over ``backend``; without ``allow_writes`` only the read tools exist. ``oauth``: an
    :class:`~planetary_defense.mcp_server.oauth.AstraeaOAuthProvider` for remote agents (ADR 0013)."""
    from planetary_defense.infrastructure.telemetry import _version

    mcp = AstraeaServer(NAME, title="ASTRAEA Planetary Defense", instructions=INSTRUCTIONS, version=_version(),
                        website_url="https://github.com/ksbn/neo-project", auth_server_provider=oauth,
                        auth=oauth.settings() if oauth is not None else None)

    # ------------------------------------------------------------------ reads

    @mcp.tool(title="Situation report", annotations=READ)
    def get_situation_report() -> Annotated[CallToolResult, v.SituationReport]:
        """Start here. The state of near-Earth objects and of the operator's work in one call: how fresh the data
        is, totals, objects per alert level, the closest recent pass, alerted passes predicted in the next 30
        days, and pending Watchlist Analyst proposals. Use the other tools to dig into what it shows."""
        today, now = backend.today(), backend.clock()
        with _errors(), backend.overview() as o:
            summary = o.catalog.summary(today)
            status = o.runs.pipeline_status()
            pending, pending_total = o.proposals.proposals(ProposalStatus.PENDING, 3, 0)
            ahead = _upcoming(o.upcoming, backend.rules, today, 30, Severity.WATCH, now)
        last_ok, run = status.last_success_at, status.last_run
        hours = round((now - last_ok).total_seconds() / 3600, 1) if last_ok else None
        hints = []
        if hours is None or hours > 36:
            hints.append("The data may be stale: the pipeline has not succeeded in the last 36 hours.")
        steps = []
        if pending_total:
            hints.append("Approve or reject proposals only if the user asks.")
            steps.append(v.NextStep(tool="list_watchlist_proposals", args={},
                                    why=f"{pending_total} proposal(s) await the operator"))
        if ahead:
            steps.append(v.NextStep(tool="get_object", args={"object": ahead[0].neo_reference_id},
                                    why=f"the first alerted pass ahead: {ahead[0].name}"))
        closest = summary.closest
        if closest:
            steps.append(v.NextStep(tool="get_object", args={"object": closest[0]},
                                    why=f"the closest recent pass: {closest[1]}"))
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
                                          latest_pass=v.Pass.of(closest[2], now)) if closest else None,
            alerted_passes_next_30_days=ahead[:5], pending_proposals=pending_total,
            pending_preview=[v.PendingBrief(proposal_id=p.id, name=p.name, kind=p.kind,
                                            suggested_priority=p.suggested_priority) for p in pending],
            hints=hints, next_steps=steps or None)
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
        passed_within_days: Annotated[int | None, Field(ge=1, le=3653, description="Latest pass in the last N "
                                                        "days (instead of passed_from).")] = None,
        passed_from: Annotated[date | None, Field(description="Latest pass on or after (YYYY-MM-DD).")] = None,
        passed_to: Annotated[date | None, Field(description="Latest pass on or before (YYYY-MM-DD).")] = None,
        watched: Annotated[bool | None, Field(description="Only watched (true) or unwatched (false).")] = None,
        sort: Annotated[SortName, Field(description="newest_pass (default), oldest_pass, closest, farthest, "
                                        "fastest, slowest, largest or name.")] = "newest_pass",
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 10,
        offset: Offset = 0,
        response_format: Format = "concise",
    ) -> Annotated[CallToolResult, v.ObjectList]:
        """Find stored near-Earth objects by name and filters (combined with AND). Each result has its latest
        recorded pass, the worst alert raised for it, and whether it is watched. Prefer filters to paging through
        everything; for one object's full picture use get_object."""
        if passed_within_days is not None and passed_from is not None:
            raise AgentError("INVALID_ARGUMENTS", "Give passed_within_days or passed_from, not both.",
                             "Drop one of them.", field="passed_within_days")
        since = backend.today() - timedelta(days=passed_within_days) if passed_within_days else passed_from
        with _errors(), backend.catalog() as catalog:
            page = catalog.list_objects(ObjectQuery(
                q=name_contains.strip() if name_contains and name_contains.strip() else None,
                hazardous=potentially_hazardous, max_distance_ld=max_miss_distance_ld,
                min_severity=_severity(min_alert_level), approach_from=since, approach_to=passed_to,
                watched=watched, sort=SORTS[sort], limit=limit, offset=offset))
        items = [v.ObjectItem.of(r, response_format, backend.clock()) for r in page.rows]
        nxt = _next(page.total, offset, len(items))
        hint = None
        if not items:
            hint = "Nothing matched. Loosen a filter, or check the spelling of name_contains."
        elif nxt is not None and page.total > 3 * limit:
            hint = f"{page.total} match. Narrow with a filter rather than paging through them."
        args = _args(name_contains=name_contains, min_alert_level=min_alert_level,
                     potentially_hazardous=potentially_hazardous, max_miss_distance_ld=max_miss_distance_ld,
                     passed_within_days=passed_within_days, passed_from=passed_from, passed_to=passed_to,
                     watched=watched, sort=(sort, "newest_pass"), limit=(limit, 10),
                     response_format=(response_format, "concise"))
        return _result(v.ObjectList(total=page.total, returned=len(items), next_offset=nxt, hint=hint,
                                    next_steps=_more("search_objects", args, nxt), data_as_of=backend.data_as_of(),
                                    items=items))

    @mcp.tool(title="Get object", annotations=READ)
    def get_object(object: ObjectRef, response_format: Format = "concise") -> Annotated[CallToolResult,
                                                                                          v.ObjectReport]:
        """Everything about one object, by name or NASA reference ID: size and hazard class, its latest and recent
        recorded passes, the next pass NASA/JPL predicts, its alerts, its orbit (MOID = how close its orbit comes
        to Earth's) and how it is watched. A name matching several objects returns the choices."""
        with _errors(), backend.catalog() as catalog:
            detail = catalog.get_object(_resolve(catalog, object))
        report = v.ObjectReport.of(detail, backend.today(), response_format, backend.clock())
        return _result(report.model_copy(update={"data_as_of": backend.data_as_of()}))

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
        with _errors(), backend.upcoming() as reader:
            items = _upcoming(reader, backend.rules, today, within_days, _severity(min_alert_level),
                              backend.clock())
        page = items[offset:offset + limit]
        nxt = _next(len(items), offset, len(page))
        hint = f"{len(items)} passes; raise min_alert_level to see only the notable ones." if nxt is not None else None
        args = _args(within_days=(within_days, 30), min_alert_level=min_alert_level, limit=(limit, 10))
        return _result(v.UpcomingList(total=len(items), returned=len(page), next_offset=nxt, hint=hint,
                                      next_steps=_more("list_upcoming_passes", args, nxt),
                                      within_days=within_days, data_as_of=backend.data_as_of(), items=page))

    @mcp.tool(title="Watchlist", annotations=READ)
    def get_watchlist(limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 25,
                      offset: Offset = 0) -> Annotated[CallToolResult, v.WatchlistView]:
        """The objects the operator watches, newest first: priority, alert threshold (LD), note, tags, and whether
        it came from an approved proposal. For an object's current state use get_object."""
        with _errors(), backend.catalog() as catalog:
            page = catalog.list_watchlist(limit, offset)
        items = [v.WatchView.of(e) for e in page.entries]
        nxt = _next(page.total, offset, len(items))
        return _result(v.WatchlistView(total=page.total, returned=len(items), next_offset=nxt,
                                       next_steps=_more("get_watchlist", _args(limit=(limit, 25)), nxt), items=items))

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
        with _errors(), backend.proposals() as store:
            found, total = store.proposals(status, limit, offset)
        items = [v.ProposalItem.of(p, response_format, backend.clock()) for p in found]
        hint = None
        if not items and status is ProposalStatus.PENDING and offset == 0:
            hint = "Nothing pending. run_watchlist_analyst looks for new candidates (if the user wants that)."
        nxt = _next(total, offset, len(items))
        args = _args(status=(status.value, "pending"), limit=(limit, 10), response_format=(response_format, "concise"))
        return _result(v.ProposalList(total=total, returned=len(items), next_offset=nxt, hint=hint,
                                      next_steps=_more("list_watchlist_proposals", args, nxt), status=status.value,
                                      items=items))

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
        with _errors(), backend.catalog() as catalog:
            ref = _resolve(catalog, object)
            result = catalog.watch(WatchRequest(ref, Priority(priority), alert_threshold_ld, note,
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
        with _errors(), backend.analyst() as analyst:
            out = analyst.analyze(backend.today(), now=backend.clock(), max_proposals=max_proposals,
                                  horizon_days=horizon_days, use_llm=use_llm)
        hint = ("Show the user the proposals; approve or reject only on their word." if out.proposals
                else "No new proposals: every candidate pass was already decided.")
        return _result(v.AnalysisView(
            candidates=out.candidates, created=out.created, updated=out.updated, unchanged=out.unchanged,
            decided_by=out.source, model=out.model, fallback_reason=out.fallback_reason if out.fallback_used else None,
            skipped=[v.SkippedItem(neo_reference_id=x.neo_reference_id, name=x.name, reason=x.reason)
                     for x in out.skipped],
            proposals=[v.ProposalItem.of(p, "concise", backend.clock()) for p in out.proposals], hint=hint))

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
        with _errors(), backend.analyst() as analyst:
            out = analyst.approve(proposal_id.lower(), ApprovalChoice(priority, alert_threshold_ld, note,
                                                                        tuple(tags or ())))
        return _result(v.WriteResult(outcome="watched" if out.created else "watchlist entry updated or already set",
                                     entry=v.WatchView.of(out.entry)))

    @mcp.tool(title="Reject a proposal",
              annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                          open_world_hint=False))
    def reject_proposal(proposal_id: ProposalId) -> Annotated[CallToolResult, v.WriteResult]:
        """Reject a pending or dismissed proposal; the watchlist is not changed and the same pass is not proposed
        again. Only on the user's explicit decision."""
        with _errors(), backend.analyst() as analyst:
            rejected = analyst.reject(proposal_id.lower())
        return _result(v.WriteResult(outcome="rejected",
                                     proposal=v.ProposalItem.of(rejected, "concise", backend.clock())))

    return mcp
