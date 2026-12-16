"""What the MCP tools read and write (ADR 0010), opened per tool call, divided by need.

Every tool call works on one user's watchlist and proposals (ADR 0015): ``owner()`` says whose, at the moment of the
call (the user an agent was approved for; None without sign-in).

Each entry point opens one database connection and builds only what its tools use, so a tool's reach is visible
where it is called (``with backend.catalog() as catalog:``) and a search never constructs the Watchlist Analyst
or its LLM wiring:

==================  =================================================  ==========================================
entry point         builds                                             tools
==================  =================================================  ==========================================
``catalog()``       CatalogService (objects, history, orbits, watch)   search_objects, get_object, get_watchlist,
                                                                       watch_object
``upcoming()``      the predicted-pass reader                          list_upcoming_passes
``proposals()``     the proposal store (reads only)                    list_watchlist_proposals
``analyst()``       the Watchlist Analyst (store, rules, LLM)          run_watchlist_analyst, approve_proposal,
                                                                       reject_proposal
``overview()``      catalog + run status + predicted passes +          get_situation_report
                    proposals, on one connection
==================  =================================================  ==========================================
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import cached_property
from typing import Any, Final

import psycopg

from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.application.ports import ChatClient, ProposalStore, RunReader, UpcomingReader
from planetary_defense.application.watchlist_analyst import WatchlistAnalyst
from planetary_defense.domain.anomaly_rules import AlertThresholds, Rule, default_rules
from planetary_defense.domain.proposals import ProposalCriteria

ConnectionFactory = Callable[[], AbstractContextManager[psycopg.Connection]]
FRESHNESS_TTL_S: Final = 60.0
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Overview:
    """Everything the situation report reads, on one connection."""

    catalog: CatalogService
    runs: RunReader
    upcoming: UpcomingReader
    proposals: ProposalStore


@dataclass(frozen=True)
class Backend:
    open_connection: ConnectionFactory
    today: Callable[[], date] = date.today
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    thresholds: AlertThresholds | None = None
    llm: ChatClient | None = None
    llm_missing_reason: str = "no LLM provider is configured"
    owner: Callable[[], str | None] = lambda: None  # raises AccessRevoked when the agent's user lost access
    _memo: dict[str, tuple[float, Any]] = field(default_factory=dict, compare=False, repr=False)

    @cached_property
    def rules(self) -> tuple[Rule, ...]:
        return tuple(default_rules(self.thresholds))

    def data_as_of(self) -> datetime | None:
        """When the pipeline last succeeded (cached for a minute); None if unknown. Never fails a tool call."""
        from planetary_defense.infrastructure.repository import IngestionRunRepository

        hit = self._memo.get("data_as_of")
        if hit is not None and time.monotonic() - hit[0] < FRESHNESS_TTL_S:
            return hit[1]
        try:
            with self.open_connection() as conn:
                value = IngestionRunRepository(conn).pipeline_status().last_success_at
        except Exception as exc:  # noqa: BLE001 - freshness is a courtesy, never a failure
            logger.warning("Could not read when the data was last synced: %s", type(exc).__name__)
            return hit[1] if hit is not None else None
        self._memo["data_as_of"] = (time.monotonic(), value)
        return value

    # ------------------------------------------------------------------ entry points

    @contextmanager
    def catalog(self) -> Iterator[CatalogService]:
        owner = self.owner()
        with self.open_connection() as conn:
            yield _catalog(conn, owner)

    @contextmanager
    def upcoming(self) -> Iterator[UpcomingReader]:
        from planetary_defense.infrastructure.repository import OrbitRepository

        with self.open_connection() as conn:
            yield OrbitRepository(conn)

    @contextmanager
    def proposals(self) -> Iterator[ProposalStore]:
        from planetary_defense.infrastructure.proposal_repository import ProposalRepository

        owner = self.owner()
        with self.open_connection() as conn:
            yield ProposalRepository(conn, owner=owner)

    @contextmanager
    def analyst(self) -> Iterator[WatchlistAnalyst]:
        from planetary_defense.infrastructure.catalog_repository import ObjectRepository
        from planetary_defense.infrastructure.proposal_repository import ProposalRepository
        from planetary_defense.infrastructure.repository import OrbitRepository

        owner = self.owner()
        with self.open_connection() as conn:
            catalog = _catalog(conn, owner)
            criteria = ProposalCriteria.from_thresholds(self.thresholds or AlertThresholds())
            yield WatchlistAnalyst(ObjectRepository(conn, owner=owner), OrbitRepository(conn),
                                   ProposalRepository(conn, owner=owner),
                                   self.rules, criteria, inspect=catalog.get_object, chat=self.llm,
                                   chat_missing_reason=self.llm_missing_reason)

    @contextmanager
    def overview(self) -> Iterator[Overview]:
        from planetary_defense.infrastructure.proposal_repository import ProposalRepository
        from planetary_defense.infrastructure.repository import IngestionRunRepository, OrbitRepository

        owner = self.owner()
        with self.open_connection() as conn:
            yield Overview(_catalog(conn, owner), IngestionRunRepository(conn), OrbitRepository(conn),
                           ProposalRepository(conn, owner=owner))


def _catalog(conn: psycopg.Connection, owner: str | None) -> CatalogService:
    from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
    from planetary_defense.infrastructure.repository import AsteroidRepository, OrbitRepository

    return CatalogService(ObjectRepository(conn, owner=owner), AsteroidRepository(conn), OrbitRepository(conn),
                          WatchlistRepository(conn, owner=owner))
