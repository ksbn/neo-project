"""Read-only tools for the briefing agent.

Each tool is a thin view over the same application services the REST API uses, and
returns JSON in the API's own shapes (``api/schemas.py``, i.e. ``openapi.yaml``), so the
agent sees exactly what the dashboards see. Nothing here writes, and nothing calls NASA:
orbits and predicted passes come from the local cache only.

Errors are translated before they reach the model: a project error becomes a short,
safe ``ToolError`` message (the SDK's tool runner would otherwise send ``repr(exc)``,
which for a database error includes connection details).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final, Literal

from anthropic import beta_tool
from anthropic.lib.tools import ToolError

from planetary_defense.api.schemas import (
    Approach,
    ObjectDetailOut,
    ObjectPage,
    ObjectSummary,
    Pagination,
    SummaryOut,
    WatchlistEntryOut,
    WatchlistPageOut,
    severity_name,
)
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.dashboard_service import score_upcoming
from planetary_defense.application.ports import RunReader, UpcomingReader
from planetary_defense.domain.anomaly_rules import Rule
from planetary_defense.domain.catalog import ObjectQuery, SortKey
from planetary_defense.domain.errors import NeoError, NotFound, StorageError
from planetary_defense.domain.models import Severity

MAX_LIST: Final = 25
MAX_UPCOMING_DAYS: Final = 3653
HISTORY_IN_DETAIL: Final = 10

SeverityName = Literal["info", "watch", "warning", "critical"]


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass
class BriefingData:
    """What the tools read from. One open database connection backs all of it for one briefing."""

    catalog: CatalogService
    runs: RunReader
    upcoming: UpcomingReader
    rules: tuple[Rule, ...]
    today: date
    now: datetime


@contextmanager
def _translated_errors() -> Iterator[None]:
    """Turn project errors into short messages the model can act on; never leak driver text."""
    try:
        yield
    except NotFound as exc:
        raise ToolError(str(exc)) from exc
    except ValueError as exc:  # an invalid filter, e.g. a malformed date or approach_from after approach_to
        raise ToolError(f"Invalid arguments: {exc}") from exc
    except StorageError as exc:
        raise ToolError("The database could not be read for this call; say so in the briefing.") from exc
    except NeoError as exc:
        raise ToolError("This data is unavailable right now; say so in the briefing.") from exc


def build_tools(data: BriefingData) -> list[Any]:
    """The agent's tool set, bound to one briefing's data."""

    @beta_tool
    def get_summary() -> str:
        """Totals over every stored near-Earth object: counts, objects per alert level (worst alert on their
        latest pass), the closest latest pass, when the pipeline last synced, and approaches per day for the
        last 14 days. Start here."""
        with _translated_errors():
            return _json(SummaryOut.of(data.catalog.summary(data.today)).model_dump(mode="json"))

    @beta_tool
    def get_pipeline_status() -> str:
        """The latest ingestion run (status, date range, counts, error if it failed) and when the data was last
        refreshed successfully. Use it to judge whether the data is fresh enough to trust."""
        with _translated_errors():
            status = data.runs.pipeline_status()
            run = status.last_run
            last_ok = status.last_success_at
            return _json({
                "last_success_at": last_ok.astimezone(UTC).isoformat() if last_ok else None,
                "hours_since_success": round((data.now - last_ok).total_seconds() / 3600, 1) if last_ok else None,
                "last_run": None if run is None else {
                    "status": run.status.value, "finished_at": run.finished_at.astimezone(UTC).isoformat(),
                    "start_date": run.start_date.isoformat(), "end_date": run.end_date.isoformat(),
                    "fetched": run.fetched, "inserted": run.inserted, "updated": run.updated,
                    "new_approaches": run.new_approaches, "invalid": run.invalid, "missing_dates": run.missing_dates,
                    "error_category": run.error_category, "error_message": run.error_message,
                },
            })

    @beta_tool
    def list_objects(
        min_severity: SeverityName | None = None,
        hazardous: bool | None = None,
        max_distance_ld: float | None = None,
        approach_from: str | None = None,
        approach_to: str | None = None,
        sort: SortKey = "-approach_date",
        limit: int = 15,
    ) -> str:
        """Stored objects with their latest recorded pass and the worst alert raised for it, filtered and sorted.

        Args:
            min_severity: Only objects whose latest pass raised an alert at least this severe.
            hazardous: Only objects NASA classifies as potentially hazardous (true) or not (false).
            max_distance_ld: Only objects whose latest pass came at most this close, in lunar distances.
            approach_from: Only latest passes on or after this date (YYYY-MM-DD, UTC).
            approach_to: Only latest passes on or before this date (YYYY-MM-DD, UTC).
            sort: Sort order; a leading "-" means descending. "distance" = closest first.
            limit: How many objects to return (1-25).
        """
        with _translated_errors():
            limit = max(1, min(MAX_LIST, limit))
            query = ObjectQuery(
                min_severity=Severity[min_severity.upper()] if min_severity else None, hazardous=hazardous,
                max_distance_ld=max_distance_ld,
                approach_from=date.fromisoformat(approach_from) if approach_from else None,
                approach_to=date.fromisoformat(approach_to) if approach_to else None, sort=sort, limit=limit,
            )
            page = data.catalog.list_objects(query)
            body = ObjectPage(items=[ObjectSummary.of(r) for r in page.rows],
                              pagination=Pagination.of(page.total, limit, 0))
            return _json(body.model_dump(mode="json"))

    @beta_tool
    def get_object(neo_reference_id: str) -> str:
        """Everything about one object: size, latest and recent recorded passes, cached orbit (all null when not
        cached), NASA/JPL's next predicted Earth pass, its alerts and whether it is on the watchlist.

        Args:
            neo_reference_id: NASA's reference ID of the object, e.g. "2524522".
        """
        with _translated_errors():
            detail = ObjectDetailOut.of_detail(data.catalog.get_object(neo_reference_id.strip()), data.today)
            body = detail.model_dump(mode="json")
            body["approach_history"] = body["approach_history"][:HISTORY_IN_DETAIL]
            return _json(body)

    @beta_tool
    def list_upcoming_passes(within_days: int = 30, alerted_only: bool = False, limit: int = 15) -> str:
        """NASA/JPL's predicted Earth passes from today on, for objects whose orbit is cached, soonest first, each
        scored by the same anomaly rules as recorded passes (so a close or hazardous pass is flagged in advance).

        Args:
            within_days: How far ahead to look, in days (1-3653).
            alerted_only: Only passes that raise at least a watch-level alert.
            limit: How many passes to return (1-25).
        """
        with _translated_errors():
            within_days = max(1, min(MAX_UPCOMING_DAYS, within_days))
            limit = max(1, min(MAX_LIST, limit))
            passes = data.upcoming.upcoming_approaches(data.today, data.today + timedelta(days=within_days), 1000)
            worst: dict[tuple[str, date], Any] = {}
            for alert in score_upcoming(passes, data.rules):
                if alert.close_approach_date is None or alert.severity < Severity.WATCH:
                    continue
                key = (alert.neo_reference_id, alert.close_approach_date)
                if key not in worst or alert.severity > worst[key].severity:
                    worst[key] = alert
            rows = []
            for p in passes:
                alert = worst.get((p.neo_reference_id, p.approach.close_approach_date))
                if alerted_only and alert is None:
                    continue
                rows.append({
                    "neo_reference_id": p.neo_reference_id, "name": p.name,
                    "potentially_hazardous": p.is_potentially_hazardous,
                    "estimated_diameter_max_m": (p.estimated_diameter_max_km * 1000
                                                 if p.estimated_diameter_max_km else None),
                    "approach": Approach.of(p.approach).model_dump(mode="json"),
                    "days_from_today": (p.approach.close_approach_date - data.today).days,
                    "predicted_alert": None if alert is None else {"severity": severity_name(alert.severity),
                                                                  "rule": alert.rule, "message": alert.message},
                })
            return _json({"within_days": within_days, "total": len(rows), "items": rows[:limit],
                          "covers": "objects with a cached orbit only"})

    @beta_tool
    def list_watchlist() -> str:
        """The objects the operator follows, newest first, with priority, alert threshold (LD) and notes."""
        with _translated_errors():
            page = data.catalog.list_watchlist(50, 0)
            body = WatchlistPageOut(items=[WatchlistEntryOut.of(e) for e in page.entries],
                                    pagination=Pagination.of(page.total, 50, 0))
            return _json(body.model_dump(mode="json"))

    return [get_summary, get_pipeline_status, list_objects, get_object, list_upcoming_passes, list_watchlist]


def tool_names(tools: Iterable[Any]) -> list[str]:
    return [t.name for t in tools]
