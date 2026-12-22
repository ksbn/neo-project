"""Fetch NASA NeoWs asteroid data for a date range and upsert it into PostgreSQL.

Usage::

    python pipeline.py                                  # today only
    python pipeline.py --start-date 2024-01-01          # a single day
    python pipeline.py --start 2024-01-01 --end 2024-01-20
    python pipeline.py --start-date 2024-01-01 --dry-run   # fetch + validate, no DB writes

Long ranges are fetched in 7-day windows (the NeoWs limit). Each window is
written in its own transaction, so an interrupted run keeps completed windows,
and re-running any range is safe because the upsert is idempotent.

Exit codes (see :class:`ExitCode`):
    0  success
    1  configuration error (e.g. missing .env settings)
    2  invalid command-line arguments
    3  NASA API unavailable or rate limited (retry later)
    4  database error
    5  partial run: some windows were committed before a later window failed
    7  NASA rejected the request (other HTTP 4xx) or answered in an unexpected format;
       retrying won't help
    130 interrupted (Ctrl+C)

An invalid or revoked NASA_API_KEY (HTTP 401/403) is a configuration error (1),
not an outage (3). This module is the composition root: it reads settings once,
builds the NASA client and the repository, hands them to
:class:`application.ingest_feed.IngestService`, and maps typed errors to exit codes and log
labels through :data:`CLI_OUTCOMES`. That table is the CLI's only knowledge of
the error hierarchy.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import date
from enum import IntEnum
from typing import Any

from planetary_defense.application import metrics
from planetary_defense.application.enrich_orbit import OrbitEnricher, warm_orbits, warm_targets
from planetary_defense.application.ingest_feed import (
    AlertRecorder,
    DryRunStore,
    IngestionRunRecorder,
    IngestService,
    LogObserver,
    MetricsObserver,
    PipelineStats,
    RunObserver,
    SeenAsteroids,
    WindowFailed,
)
from planetary_defense.application.ports import AlertStore, AsteroidStore, FeedSource, OrbitCache, OrbitSource, RunLog
from planetary_defense.config import Settings
from planetary_defense.domain.anomaly_rules import default_rules
from planetary_defense.domain.errors import (
    ConfigError,
    FeedContractError,
    NeoError,
    StorageError,
    UpstreamAuthError,
    UpstreamError,
    UpstreamRequestError,
)
from planetary_defense.infrastructure.db import connect
from planetary_defense.infrastructure.log_format import configure as configure_log_output
from planetary_defense.infrastructure.nasa_client import NeoWsClient
from planetary_defense.infrastructure.repository import (
    AlertRepository,
    AsteroidRepository,
    IngestionRunRepository,
    OrbitRepository,
)

__all__ = ["CLI_OUTCOMES", "ExitCode", "PipelineStats", "WindowFailed", "main", "outcome", "parse_args"]

logger = logging.getLogger("pipeline")


class ExitCode(IntEnum):
    """Process exit codes (6 is reserved for ``scripts/migrate.sh``)."""

    OK = 0
    CONFIG_ERROR = 1
    USAGE_ERROR = 2
    API_UNAVAILABLE = 3
    DATABASE_ERROR = 4
    PARTIAL = 5
    CONTRACT_ERROR = 7
    INTERRUPTED = 130


# Most specific class wins (see outcome()); every NeoError resolves through NeoError itself.
CLI_OUTCOMES: dict[type[NeoError], tuple[ExitCode, str]] = {
    ConfigError: (ExitCode.CONFIG_ERROR, "Configuration error"),
    UpstreamAuthError: (ExitCode.CONFIG_ERROR, "NASA rejected the API key"),
    UpstreamRequestError: (ExitCode.CONTRACT_ERROR, "NASA rejected the request"),
    FeedContractError: (ExitCode.CONTRACT_ERROR, "NeoWs response did not match the expected format"),
    UpstreamError: (ExitCode.API_UNAVAILABLE, "NASA API error"),
    StorageError: (ExitCode.DATABASE_ERROR, "Database error"),
    NeoError: (ExitCode.CONFIG_ERROR, "Unexpected operational error"),
}


def outcome(exc: NeoError) -> tuple[ExitCode, str]:
    """Exit code and log label for ``exc``. Never raises, whatever the subclass."""
    for kind in type(exc).__mro__:
        if kind in CLI_OUTCOMES:
            return CLI_OUTCOMES[kind]
    raise AssertionError("unreachable: NeoError is always in CLI_OUTCOMES")  # pragma: no cover

FeedFactory = Callable[[Settings], AbstractContextManager[FeedSource]]
StoreFactory = Callable[[Settings], AbstractContextManager[AsteroidStore]]
RunLogFactory = Callable[[Settings], AbstractContextManager[RunLog]]
AlertStoreFactory = Callable[[Settings], AbstractContextManager[AlertStore]]
OrbitCacheFactory = Callable[[Settings], AbstractContextManager[OrbitCache]]
OrbitSourceFactory = Callable[[Settings], AbstractContextManager[OrbitSource]]


def open_nasa_feed(settings: Settings) -> NeoWsClient:
    """Default FeedSource: the real NeoWs client with the batch retry profile."""
    return NeoWsClient(settings.nasa_api_key())


@contextmanager
def open_postgres_store(settings: Settings) -> Iterator[AsteroidRepository]:
    """Default AsteroidStore: a repository on a fresh connection, closed afterwards."""
    with connect(settings.db()) as conn:
        yield AsteroidRepository(conn)


@contextmanager
def open_postgres_run_log(settings: Settings) -> Iterator[IngestionRunRepository]:
    """Default RunLog: its own autocommit connection, so a run is recorded even
    when a write on the data connection failed and was rolled back."""
    with connect(settings.db(), autocommit=True, application_name="neo-pipeline-runlog") as conn:
        yield IngestionRunRepository(conn)


@contextmanager
def open_postgres_orbit_cache(settings: Settings) -> Iterator[OrbitRepository]:
    with connect(settings.db(), application_name="neo-pipeline-orbits") as conn:
        yield OrbitRepository(conn)


def open_nasa_orbit_source(settings: Settings) -> NeoWsClient:
    """The NASA client with the batch retry profile: nobody is waiting on a scheduled run."""
    return NeoWsClient(settings.nasa_api_key())


@contextmanager
def open_postgres_alert_store(settings: Settings) -> Iterator[AlertRepository]:
    """Default AlertStore: its own connection, so alerts never share a transaction with the data."""
    with connect(settings.db(), application_name="neo-pipeline-alerts") as conn:
        yield AlertRepository(conn)


DEFAULT_WARM_LIMIT = 100


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load NASA NeoWs asteroid data into PostgreSQL.",
        epilog="Exit codes: 0 ok, 1 config error (incl. rejected API key), 2 bad arguments, 3 NASA API unavailable, "
        "4 database error, 5 partial run (re-run the same range to finish), 7 NASA rejected the request or changed "
        "its format, 130 interrupted.",
    )
    parser.add_argument(
        "--start-date", "--start",
        type=date.fromisoformat,
        help="First day to fetch (YYYY-MM-DD). Defaults to --end-date, or today.",
    )
    parser.add_argument(
        "--end-date", "--end",
        type=date.fromisoformat,
        help="Last day to fetch, inclusive (YYYY-MM-DD). Defaults to --start-date.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate without writing to the database.")
    parser.add_argument(
        "--no-warm-orbits",
        action="store_true",
        help="Don't cache orbits and predicted passes (NASA /neo/{id}) for this run's asteroids.",
    )
    parser.add_argument(
        "--warm-limit",
        type=int,
        default=DEFAULT_WARM_LIMIT,
        metavar="N",
        help=f"Cache orbits for at most N of this run's asteroids, warning and critical alerts first "
        f"(default: {DEFAULT_WARM_LIMIT}). Already-fresh orbits cost no NASA call.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    args = parser.parse_args(argv)

    args.start_date = args.start_date or args.end_date or date.today()
    args.end_date = args.end_date or args.start_date
    if args.warm_limit < 0:
        parser.error("--warm-limit must not be negative")
    if args.end_date < args.start_date:
        parser.error(f"--end-date ({args.end_date}) is before --start-date ({args.start_date})")  # exits with 2
    return args


def configure_logging(level: str) -> None:
    configure_log_output(level)


def _exit_code_for_failure(exc: WindowFailed, stats: PipelineStats, dry_run: bool) -> ExitCode:
    """Log a window failure and map it to an exit code."""
    code, label = outcome(exc.cause)
    logger.error("%s on %s..%s: %s", label, exc.window_start, exc.window_end, exc.cause)

    if stats.windows_done and not dry_run:
        logger.error(
            "Partial run: %d of %d windows were committed before the failure (cause: %s, exit code %d without "
            "the partial progress). Re-run the same range to finish (safe: the upsert is idempotent).",
            stats.windows_done, stats.windows_total, label, code,
        )
        return ExitCode.PARTIAL
    return code


def _warm_orbits(
    settings: Settings,
    targets: list[str],
    limit: int,
    open_orbit_cache: OrbitCacheFactory,
    open_orbit_source: OrbitSourceFactory,
) -> None:
    """Cache the orbits and predicted passes of this run's asteroids (most urgent first), so their 3D view
    opens instantly and the upcoming-approaches panel knows when they pass next.

    Best effort: the data is already saved, so nothing here changes the exit code.
    """
    if not targets or limit == 0:
        return
    try:
        with open_orbit_cache(settings) as cache, open_orbit_source(settings) as source:
            enricher = OrbitEnricher(cache, source, max_age=settings.orbit_cache_max_age())
            warm_orbits(enricher, targets, limit=limit)
    except NeoError as exc:
        logger.warning("Skipped warming orbits: %s", exc)


def _log_table_size(store: AsteroidStore) -> None:
    """Informational only: every window is already committed, so a failure here must not change the exit code."""
    try:
        logger.info("Table now holds %d asteroids", store.count())
    except StorageError as exc:
        logger.warning("Could not count stored asteroids: %s", exc)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    open_feed: FeedFactory = open_nasa_feed,
    open_store: StoreFactory = open_postgres_store,
    open_run_log: RunLogFactory = open_postgres_run_log,
    open_alert_store: AlertStoreFactory = open_postgres_alert_store,
    open_orbit_cache: OrbitCacheFactory = open_postgres_orbit_cache,
    open_orbit_source: OrbitSourceFactory = open_nasa_orbit_source,
) -> int:
    """Run the CLI. The keyword arguments are the seams tests use to inject fakes."""
    args = parse_args(argv)
    configure_logging(args.log_level)
    providers = None if args.dry_run else _start_telemetry(settings)
    started = time.monotonic()
    code: int | None = None
    try:
        code = _run(args, settings, open_feed=open_feed, open_store=open_store, open_run_log=open_run_log,
                    open_alert_store=open_alert_store, open_orbit_cache=open_orbit_cache,
                    open_orbit_source=open_orbit_source)
        return code
    finally:
        if not args.dry_run:
            _record_run(code, time.monotonic() - started)
        if providers is not None:  # a short job: flush everything, the run's own counts included
            from planetary_defense.infrastructure import telemetry as otel

            otel.shutdown(providers)


#: Metric outcome per exit code; any other code is "failed", with the code's name as the reason.
RUN_OUTCOMES: dict[int, str] = {ExitCode.OK: "ok", ExitCode.PARTIAL: "partial", ExitCode.INTERRUPTED: "interrupted"}


def _start_telemetry(settings: Settings | None) -> Any:
    """Telemetry providers when TELEMETRY_ENABLED is true (ADR 0009), else None. Never stops the run."""
    try:
        settings = settings or Settings.load()
        config = settings.telemetry()
    except ConfigError as exc:  # the run itself reports a broken configuration; telemetry just stays off
        logger.warning("Telemetry off: %s", exc)
        return None
    if config is None:
        return None
    from planetary_defense.infrastructure import telemetry as otel

    providers = otel.setup(config, "astraea-pipeline")
    # Read when the run's metrics are flushed at the end, so the gauges show the state the run left behind.
    db = settings.db()
    otel.watch_system(lambda: connect(db, connect_timeout=5, application_name="neo-pipeline"))
    return providers


def _record_run(code: int | None, seconds: float) -> None:
    """One run's outcome: ``None`` means it crashed with an unexpected exception."""
    if code is None:
        attributes = {"outcome": "crashed"}
    elif code in RUN_OUTCOMES:
        attributes = {"outcome": RUN_OUTCOMES[code]}
    else:
        attributes = {"outcome": "failed", "reason": ExitCode(code).name.lower()}
    metrics.PIPELINE_RUNS.add(1, attributes)
    metrics.PIPELINE_DURATION.record(seconds, {"outcome": attributes["outcome"]})


def _run(
    args: argparse.Namespace,
    settings: Settings | None,
    *,
    open_feed: FeedFactory,
    open_store: StoreFactory,
    open_run_log: RunLogFactory,
    open_alert_store: AlertStoreFactory,
    open_orbit_cache: OrbitCacheFactory,
    open_orbit_source: OrbitSourceFactory,
) -> int:
    stats = PipelineStats()
    try:
        settings = settings or Settings.load()
        rules = default_rules(settings.alert_thresholds())  # bad thresholds stop the run before any fetch
        # Open the store before any NASA call so a database outage doesn't waste API quota.
        store_cm = nullcontext(DryRunStore()) if args.dry_run else open_store(settings)
        # A dry run writes nothing, not even a run record.
        run_log_cm = nullcontext(None) if args.dry_run else open_run_log(settings)
        alerts_cm = nullcontext(None) if args.dry_run else open_alert_store(settings)
        with store_cm as store, run_log_cm as run_log, alerts_cm as alert_store, open_feed(settings) as feed:
            observers: list[RunObserver] = [LogObserver(logger, dry_run=args.dry_run)]
            alert_recorder = AlertRecorder(rules, alert_store) if alert_store is not None else None
            if alert_recorder is not None:
                observers.append(alert_recorder)
            if run_log is not None:
                observers.append(IngestionRunRecorder(run_log))
            if not args.dry_run:
                observers.append(MetricsObserver())
            seen = SeenAsteroids()
            observers.append(seen)
            service = IngestService(feed, store, observers)
            service.run(args.start_date, args.end_date, stats)
            if not args.dry_run:
                _log_table_size(store)
            if alert_recorder is not None and not args.no_warm_orbits:
                _warm_orbits(settings, warm_targets(alert_recorder.alerts, seen.ids), args.warm_limit,
                             open_orbit_cache, open_orbit_source)
    except WindowFailed as exc:
        return _exit_code_for_failure(exc, stats, args.dry_run)
    except NeoError as exc:
        code, label = outcome(exc)
        logger.error("%s: %s", label, exc)
        return code
    except KeyboardInterrupt:
        logger.warning(
            "Interrupted after %d of %d windows; completed windows were committed",
            stats.windows_done, stats.windows_total,
        )
        return ExitCode.INTERRUPTED
    # Anything else is a bug: let it crash with a full traceback.
    return ExitCode.OK


if __name__ == "__main__":
    sys.exit(main())
