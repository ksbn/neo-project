"""Our own telemetry (ADR 0009): named metrics and a tracer, through the vendor-neutral OpenTelemetry API.

Until :func:`infrastructure.telemetry.install` sets real providers these are no-ops (the API hands out proxies that
start recording once a provider exists), so application code can record unconditionally. Attribute values are
small closed sets (kind, status, outcome...), never IDs, names or free text, to keep metric cardinality low and
telemetry free of secrets.
"""

from __future__ import annotations

import logging
import resource
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation

logger = logging.getLogger(__name__)

SCOPE: Final = "planetary_defense"

meter = metrics.get_meter(SCOPE)
tracer = trace.get_tracer(SCOPE)

ANALYSIS_RUNS = meter.create_counter(
    "astraea.analysis.runs", unit="{run}",
    description="Watchlist Analyst runs, by who decided (agent or rules) and whether the rules had to step in")
ANALYSIS_DURATION = meter.create_histogram(
    "astraea.analysis.duration", unit="s", description="Duration of a Watchlist Analyst run")
PROPOSALS_WRITTEN = meter.create_counter(
    "astraea.analysis.proposals", unit="{proposal}",
    description="Proposals an analysis wrote, by kind (watch/update), status (pending/dismissed) and source")
AGENT_TURNS = meter.create_histogram(
    "astraea.agent.turns", unit="{turn}", description="Model calls the investigation agent made in one run")
LLM_REQUESTS = meter.create_counter(
    "astraea.llm.requests", unit="{request}",
    description="Chat requests to the LLM provider, by provider and outcome (ok, rate_limited, timeout, ...)")
LLM_DURATION = meter.create_histogram(
    "astraea.llm.duration", unit="s", description="Time for one LLM chat request, retries included")
LLM_TOKENS = meter.create_counter(
    "astraea.llm.tokens", unit="{token}", description="Tokens the LLM provider reported, by type (prompt/completion)")
DECISIONS = meter.create_counter(
    "astraea.proposal.decisions", unit="{decision}",
    description="Operator decisions on proposals, by decision (approve/reject) and result")
LOGINS = meter.create_counter(
    "astraea.auth.logins", unit="{attempt}",
    description="Google sign-ins, by outcome (success, not_invited, full, full_today, inactive, cancelled, expired, "
                "failed, limited); successes also by role (account: admin or user)")
MCP_TOOL_CALLS = meter.create_counter(
    "astraea.mcp.tool_calls", unit="{call}",
    description="MCP tool calls by tool and outcome: ok or the error code (ADR 0010)")
PIPELINE_RUNS = meter.create_counter(
    "astraea.pipeline.runs", unit="{run}",
    description="neo-pipeline runs by outcome (ok, partial, failed, interrupted, crashed); failures also by reason "
                "(the exit code's name). Dry runs aren't counted")
PIPELINE_DURATION = meter.create_histogram(
    "astraea.pipeline.duration", unit="s", description="Duration of a neo-pipeline run, by outcome")
PIPELINE_OBJECTS = meter.create_counter(
    "astraea.pipeline.objects", unit="{object}",
    description="Asteroids a pipeline run handled, by change (inserted, updated, unchanged, invalid)")
ALERTS_SCORED = meter.create_counter(
    "astraea.pipeline.alerts", unit="{alert}",
    description="Alerts the anomaly rules saved during pipeline runs, by level (info, watch, warning, critical). "
                "A pass that is fetched again is scored again, so this counts scorings, not new alerts")


# --------------------------------------------------------------------------- #
# The state of the system: gauges read from the database when metrics are exported
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class SystemState:
    """What the gauges below report; one cheap query (:func:`infrastructure.repository.read_system_state`)."""

    last_success_at: datetime | None  # the newest successful pipeline run
    active_users: int
    inactive_users: int
    pending_proposals: int
    watchlist_entries: int


class SystemGauges:
    """Reads the :class:`SystemState` for the gauges, at most once per ``ttl_s``.

    With ``idle_aware`` (the API) it reads again only if a request came in since the last read (:meth:`busy`): an
    idle server keeps reporting the last state instead of waking the database (Neon suspends when idle and bills
    for the time it's awake). A failed read is logged and reports nothing new; it never breaks an export.
    """

    def __init__(self, read: Callable[[], SystemState], *, ttl_s: float = 300.0, idle_aware: bool = False,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._read, self._ttl_s, self._idle_aware, self._clock = read, ttl_s, idle_aware, clock
        self._lock = threading.Lock()
        self._state: SystemState | None = None
        self._read_at = 0.0
        self._busy = False

    def busy(self) -> None:
        """A request came in: the next export may read the database again."""
        self._busy = True

    def state(self) -> SystemState | None:
        with self._lock:
            stale = self._state is None or self._clock() - self._read_at >= self._ttl_s
            if stale and (self._state is None or self._busy or not self._idle_aware):
                self._busy = False
                self._read_at = self._clock()  # a failure also waits for the next period
                try:
                    self._state = self._read()
                except Exception as exc:  # noqa: BLE001 - an export must never fail because of the database
                    logger.warning("Could not read the system state for metrics: %s", exc)
            return self._state


_system: SystemGauges | None = None


def watch_system(gauges: SystemGauges | None) -> None:
    """Report this process's view of the system state (None stops it). One source per process."""
    global _system
    _system = gauges


def _observe(value: Callable[[SystemState], Iterable[Observation]]) -> Callable[[CallbackOptions], list[Observation]]:
    def callback(_options: CallbackOptions) -> list[Observation]:
        state = _system.state() if _system is not None else None
        return list(value(state)) if state is not None else []
    return callback


# The time, not an age: short pipeline jobs and an idle API export rarely, and an age is only right at the moment
# it is read. In PromQL the age is `time() - max(max_over_time(astraea_data_last_success_timestamp_seconds[1d]))`.
meter.create_observable_gauge(
    "astraea.data.last_success_timestamp", unit="s",
    description="When the last successful pipeline run finished (Unix time); none until one has",
    callbacks=[_observe(lambda s: [Observation(s.last_success_at.timestamp())] if s.last_success_at else [])])
meter.create_observable_gauge(
    "astraea.users", unit="{user}", description="Accounts, by state (active or inactive)",
    callbacks=[_observe(lambda s: [Observation(s.active_users, {"state": "active"}),
                                   Observation(s.inactive_users, {"state": "inactive"})])])
meter.create_observable_gauge(
    "astraea.proposals.pending", unit="{proposal}", description="Watchlist proposals waiting for a decision",
    callbacks=[_observe(lambda s: [Observation(s.pending_proposals)])])
meter.create_observable_gauge(
    "astraea.watchlist.entries", unit="{entry}", description="Objects on watchlists, all users together",
    callbacks=[_observe(lambda s: [Observation(s.watchlist_entries)])])


# --------------------------------------------------------------------------- #
# The process itself (the API): memory against Cloud Run's limit, and CPU time
# --------------------------------------------------------------------------- #

def _resident_bytes() -> int | None:
    """Resident memory now, from /proc (Linux, as on Cloud Run); None elsewhere."""
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            return int(statm.read().split()[1]) * resource.getpagesize()
    except (OSError, ValueError, IndexError):
        return None


def _memory(_options: CallbackOptions) -> list[Observation]:
    rss = _resident_bytes()
    return [Observation(rss)] if rss is not None else []


def _cpu(_options: CallbackOptions) -> list[Observation]:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return [Observation(usage.ru_utime, {"cpu.mode": "user"}), Observation(usage.ru_stime, {"cpu.mode": "system"})]


_process_watched = False


def watch_process() -> None:
    """Report this process's memory and CPU time (OpenTelemetry's process.* names), for long-lived processes;
    Cloud Run's own metrics cover the container, these show the Python process inside it. Idempotent."""
    global _process_watched
    if _process_watched:
        return
    _process_watched = True
    meter.create_observable_gauge("process.memory.usage", unit="By",
                                  description="Resident memory of the process (Linux only)", callbacks=[_memory])
    meter.create_observable_counter("process.cpu.time", unit="s",
                                    description="CPU time of the process, by mode (user, system)", callbacks=[_cpu])
