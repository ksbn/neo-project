"""Structural interfaces between the application services and the adapters.

These are ``typing.Protocol``s, so the concrete adapters (``NeoWsClient``,
``AsteroidRepository``) and the test fakes satisfy them without inheriting
anything. Pyright checks the conformance in CI (see ``tests/test_ports.py``).
Only ``domain`` types appear here, so no port depends on an adapter module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from planetary_defense.domain.catalog import (
    IdempotencyClaim,
    ObjectPage,
    ObjectQuery,
    ObjectRow,
    Summary,
    WatchlistEntry,
    WatchlistPage,
    WatchRequest,
    WatchResult,
)
from planetary_defense.domain.models import (
    AnomalyAlert,
    ApproachSummary,
    AsteroidSummary,
    CachedOrbit,
    FeedBatch,
    IngestionRun,
    Observation,
    OrbitData,
    Overview,
    PipelineStatus,
    Severity,
    UpcomingApproach,
    UpsertResult,
)
from planetary_defense.domain.proposals import (
    ApprovalChoice,
    Candidate,
    ProposalKind,
    ProposalStatus,
    Provider,
    Reason,
    WatchlistProposal,
    WatchSettings,
)


class FeedSource(Protocol):
    """Produces validated observations for one window."""

    @property
    def max_window_days(self) -> int:
        """Longest window ``fetch_records`` accepts."""
        ...

    def fetch_records(self, start_date: date, end_date: date) -> FeedBatch: ...


class AsteroidStore(Protocol):
    """Persists observations idempotently (write side): the newest per asteroid, and every approach as history."""

    def save(self, observations: Sequence[Observation]) -> UpsertResult: ...

    def count(self) -> int: ...


class AsteroidReader(Protocol):
    """Answers the dashboard's questions (read side)."""

    def overview(self) -> Overview: ...

    def list_recent(self, limit: int) -> list[AsteroidSummary]: ...

    def approach_history(self, neo_reference_id: str, limit: int) -> list[ApproachSummary]: ...

    def daily_approaches(self, since: date) -> list[tuple[date, int]]:
        """Close approaches per day from ``since`` on, oldest first."""
        ...


class RunLog(Protocol):
    """Keeps a record of pipeline runs (write side)."""

    def record(self, run: IngestionRun) -> None: ...


class RunReader(Protocol):
    """Answers "when did the pipeline last run, and did it work?" (read side)."""

    def pipeline_status(self) -> PipelineStatus: ...


class AlertStore(Protocol):
    """Keeps the anomaly alerts raised for each close approach (write side)."""

    def replace_alerts(self, passes: Sequence[tuple[str, date]], alerts: Sequence[AnomalyAlert]) -> None:
        """Make ``alerts`` the complete set for ``passes`` ((neo_reference_id, close_approach_date) pairs)."""
        ...


class OrbitSource(Protocol):
    """Where orbits come from (NASA /neo/{id}). Raises OrbitUnavailable or an UpstreamError."""

    def fetch_orbit(self, neo_reference_id: str) -> OrbitData: ...


class OrbitCache(Protocol):
    """Local copies of orbits, so the UI never waits on NASA for an asteroid it has seen."""

    def get_orbit(self, neo_reference_id: str) -> CachedOrbit | None: ...

    def put_orbit(self, orbit: CachedOrbit) -> None: ...


class AlertReader(Protocol):
    """Reads stored alerts, most urgent first (read side)."""

    def recent_alerts(self, min_severity: Severity, limit: int) -> list[AnomalyAlert]: ...


class UpcomingReader(Protocol):
    """Predicted Earth passes of the asteroids whose orbits are cached (read side)."""

    def upcoming_approaches(self, since: date, until: date, limit: int) -> list[UpcomingApproach]: ...


class ObjectReader(Protocol):
    """The REST API's catalog queries (read side)."""

    def search(self, query: ObjectQuery) -> ObjectPage: ...

    def find(self, neo_reference_id: str) -> tuple[ObjectRow, str | None] | None:
        """The object and its NASA JPL URL; None when it is not stored."""
        ...

    def alerts_for(self, neo_reference_id: str) -> list[AnomalyAlert]: ...

    def summary(self, today: date) -> Summary: ...


class WatchlistStore(Protocol):
    """The operator watchlist. ``add`` is idempotent per claim; raises AlreadyWatched, UnknownObject or
    IdempotencyKeyReused."""

    def add(self, request: WatchRequest, claim: IdempotencyClaim | None = None) -> WatchResult: ...

    def watch_of(self, neo_reference_id: str) -> WatchlistEntry | None: ...

    def entries(self, limit: int, offset: int) -> WatchlistPage:
        """Newest first."""
        ...


@dataclass(frozen=True)
class ToolCall:
    """A tool the model asked to call; ``arguments`` is the model's raw JSON text (validated by the caller)."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ChatTurn:
    """One model reply: text and/or tool calls, plus the assistant message to append to the conversation."""

    content: str | None
    tool_calls: tuple[ToolCall, ...]
    message: dict[str, Any]


class ChatClient(Protocol):
    """A chat model with tool calling, in the OpenAI-compatible message format (ADR 0005).

    Implementations: infrastructure/llm.py (OpenRouter, Gemini, Groq, Ollama) and test fakes.
    Raises LlmUnavailable on any failure (unreachable, rate-limited after retries, rejected, malformed).
    """

    @property
    def provider(self) -> Provider: ...

    @property
    def model(self) -> str: ...

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ChatTurn: ...


@dataclass(frozen=True)
class ApprovalOutcome:
    """The watchlist entry an approval produced, and how: created now, already there, or replayed."""

    entry: WatchlistEntry
    created: bool
    replayed: bool = False


class ProposalStore(Protocol):
    """Watchlist Analyst proposals (ADR 0004). Only ``approve`` touches the watchlist."""

    def watched_entries(self) -> dict[str, WatchSettings]:
        """Every watched object's priority and alert threshold (what an update proposal would change)."""
        ...

    def proposed_passes(self, neo_reference_ids: Sequence[str],
                        kind: ProposalKind = "watch") -> dict[str, dict[date, ProposalStatus]]:
        """Every pass already proposed for these objects as this kind, with its proposal's status."""
        ...

    def create(self, candidate: Candidate, reason: Reason,
               status: ProposalStatus = ProposalStatus.PENDING) -> WatchlistProposal | None:
        """A new pending (or, for the agent's skips, dismissed) proposal; None if this object's pass, or a
        pending proposal of this object, already exists (e.g. written by a concurrent run)."""
        ...

    def refresh(self, candidate: Candidate, reason: Reason) -> WatchlistProposal | None:
        """Move the object's pending proposal to a newer pass; None if it is no longer pending."""
        ...

    def proposals(self, status: ProposalStatus | None, limit: int, offset: int) -> tuple[list[WatchlistProposal], int]:
        ...

    def approve(self, proposal_id: str, choice: ApprovalChoice, claim: IdempotencyClaim | None) -> ApprovalOutcome:
        """Raises NotFound, InvalidTransition (rejected) or IdempotencyKeyReused."""
        ...

    def reject(self, proposal_id: str) -> WatchlistProposal:
        """Raises NotFound or InvalidTransition (approved)."""
        ...
