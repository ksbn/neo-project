"""``neo-analyst``: run the Watchlist Analyst once and say what needs a decision (ADR 0006).

The daily job runs it after a successful pipeline run when ``ANALYST_ENABLED=true``. It proposes;
it never touches the watchlist. With a free LLM provider configured the investigation agent decides
(ADR 0005); without one, or when the provider fails, the rules decide and the notification says why.
An invalid LLM setting is reported the same way instead of failing the job: the data is still analysed.

Each user has their own watchlist and proposals (ADR 0015), so a run analyses once for every active user who has
signed in; a database without users (local development without sign-in) is analysed once, for its unowned list.

Exit codes: 0 done (whoever decided), 1 configuration, 4 the data could not be read.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import IntEnum
from typing import Any, Final

from planetary_defense.application.ports import ChatClient
from planetary_defense.application.watchlist_analyst import AnalysisOutcome, WatchlistAnalyst
from planetary_defense.config import Settings
from planetary_defense.domain.errors import ConfigError, NeoError
from planetary_defense.domain.users import User

logger = logging.getLogger(__name__)

NO_PROVIDER: Final = "no LLM provider is configured"
NAMED_IN_NOTIFICATION: Final = 3


class ExitCode(IntEnum):
    OK = 0
    CONFIG_ERROR = 1
    DATABASE_ERROR = 4


@dataclass(frozen=True)
class Notice:
    title: str
    subtitle: str
    message: str


# --------------------------------------------------------------------------- #
# What to tell the operator
# --------------------------------------------------------------------------- #


def decided_by(out: AnalysisOutcome) -> str:
    if not (out.proposals or out.skipped or out.fallback_used):
        return "nobody: nothing new, no model calls"
    if out.source == "agent":
        calls = f", {out.agent_turns} call{'s' if out.agent_turns != 1 else ''}" if out.agent_turns else ""
        return f"agent ({out.provider} {out.model}{calls})"
    return "rules"


def report(out: AnalysisOutcome) -> str:
    """A plain-text report of the run, one line per proposal."""
    lines = [f"Watchlist Analyst: {out.candidates} candidate(s) · {out.created} new · {out.updated} updated · "
             f"{out.unchanged} already decided · {len(out.skipped)} dismissed · decided by {decided_by(out)}"]
    for p in out.proposals:
        if p.kind == "update" and p.current is not None:
            lines.append(f"  ~ {p.name}: {p.current.priority} -> {p.suggested_priority or p.current.priority}"
                         f" (update): {p.reason}")
            continue
        suggestion = ""
        if p.suggested_priority:
            threshold = (f", alert ≤ {p.suggested_alert_threshold_ld:g} LD"
                         if p.suggested_alert_threshold_ld is not None else "")
            suggestion = f" ({p.suggested_priority}{threshold})"
        lines.append(f"  + {p.name}{suggestion}: {p.reason}")
    lines += [f"  - {s.name} dismissed: {s.reason}" for s in out.skipped]
    if out.fallback_reason:
        lines.append(f"  ! the rules stepped in: {out.fallback_reason}")
    return "\n".join(lines)


def notice(out: AnalysisOutcome) -> Notice | None:
    """What the notification says; None when nothing new needs a decision and nothing went wrong."""
    new = out.proposals
    if not new and not out.skipped and not out.fallback_used:
        return None
    if new:
        named = [f"{p.name} (update: {p.suggested_priority})" if p.kind == "update"
                 else f"{p.name} ({p.suggested_priority})" if p.suggested_priority else p.name
                 for p in new[:NAMED_IN_NOTIFICATION]]
        more = len(new) - len(named)
        message = ", ".join(named) + (f" and {more} more" if more > 0 else "")
        title = f"ASTRAEA · {len(new)} new proposal{'s' if len(new) != 1 else ''}"
    else:
        message = "Nothing new to decide."
        title = "ASTRAEA · Watchlist Analyst"
    if out.skipped:
        message += f" · {len(out.skipped)} dismissed by the agent"
    subtitle = (f"Rules decided: {out.fallback_reason}" if out.fallback_used and out.fallback_reason
                else f"Decided by {decided_by(out)}")
    return Notice(title, subtitle, message)


def notify(n: Notice, run: Callable[..., Any] = subprocess.run) -> None:
    """A macOS notification. Best effort: never fails the job."""
    if sys.platform != "darwin":
        return
    script = ["on run argv",
              "display notification (item 3 of argv) with title (item 1 of argv) subtitle (item 2 of argv)",
              "end run"]
    args = ["osascript"] + [arg for line in script for arg in ("-e", line)] + ["--", n.title, n.subtitle, n.message]
    try:  # the texts go in as arguments, never into the script, so no quoting can break it
        run(args, check=False, timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not show the notification: %s", exc)


# --------------------------------------------------------------------------- #
# Wiring (the composition root for the job)
# --------------------------------------------------------------------------- #

AnalystFactory = Callable[[Settings, ChatClient | None, str, str | None], AbstractContextManager[WatchlistAnalyst]]
OwnerLister = Callable[[Settings], list[str | None]]


def build_chat(settings: Settings) -> tuple[ChatClient | None, str]:
    """The configured free provider, or None and why. A bad LLM setting means rules, not a failed job."""
    try:
        config = settings.llm_config()
    except ConfigError as exc:
        return None, str(exc)
    if config is None:
        return None, NO_PROVIDER
    from planetary_defense.infrastructure.llm import HttpLlmClient

    return HttpLlmClient(config), NO_PROVIDER


def postgres_owners(settings: Settings) -> list[str | None]:
    """Whose watchlists to analyse: every active user who has signed in; [None] when there are no users at all."""
    from planetary_defense.infrastructure.db import connect
    from planetary_defense.infrastructure.user_repository import UserRepository

    with connect(settings.db(), connect_timeout=5, application_name="neo-analyst") as conn:
        return analysed_owners(UserRepository(conn).all())


def analysed_owners(users: Sequence[User]) -> list[str | None]:
    """Active users who have signed in; [None] (the unowned list) when the allow-list is empty."""
    if not users:
        return [None]
    return [u.id for u in users if u.active and u.signed_up]


@contextmanager
def open_postgres_analyst(settings: Settings, chat: ChatClient | None, missing: str,
                          owner: str | None = None) -> Iterator[WatchlistAnalyst]:
    from planetary_defense.application.catalog_service import CatalogService
    from planetary_defense.domain.anomaly_rules import default_rules
    from planetary_defense.domain.proposals import ProposalCriteria
    from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
    from planetary_defense.infrastructure.db import connect
    from planetary_defense.infrastructure.proposal_repository import ProposalRepository
    from planetary_defense.infrastructure.repository import AsteroidRepository, OrbitRepository

    thresholds = settings.alert_thresholds()
    with connect(settings.db(), connect_timeout=5, application_name="neo-analyst") as conn:
        objects, orbits = ObjectRepository(conn, owner=owner), OrbitRepository(conn)
        catalog = CatalogService(objects, AsteroidRepository(conn), orbits, WatchlistRepository(conn, owner=owner))
        yield WatchlistAnalyst(objects, orbits, ProposalRepository(conn, owner=owner), default_rules(thresholds),
                               ProposalCriteria.from_thresholds(thresholds), inspect=catalog.get_object,
                               chat=chat, chat_missing_reason=missing)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the ASTRAEA Watchlist Analyst once: propose objects to watch.")
    parser.add_argument("--if-enabled", action="store_true",
                        help="Do nothing unless ANALYST_ENABLED is true (used by the daily job).")
    parser.add_argument("--max-proposals", type=int, default=10, choices=range(1, 51), metavar="1-50",
                        help="Most new or updated proposals in this run (default 10).")
    parser.add_argument("--horizon-days", type=int, choices=range(1, 3654), metavar="1-3653",
                        help="How far ahead predicted passes are considered (default ANALYST_HORIZON_DAYS, else 365).")
    parser.add_argument("--rules-only", action="store_true", help="Don't use the LLM agent, only the rules.")
    parser.add_argument("--no-notify", action="store_true", help="Don't show a macOS notification.")
    parser.add_argument("--print", action="store_true", help="Print the report.")
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    make_chat: Callable[[Settings], tuple[ChatClient | None, str]] = build_chat,
    open_analyst: AnalystFactory = open_postgres_analyst,
    owners: OwnerLister = postgres_owners,
    notifier: Callable[[Notice], None] = notify,
    today: Callable[[], date] = date.today,
) -> int:
    args = parse_args(argv)
    from planetary_defense.infrastructure import log_format

    log_format.configure("INFO", settings)
    try:
        settings = settings or Settings.load()
        if args.if_enabled and not settings.analyst_enabled():
            return ExitCode.OK
        horizon = args.horizon_days or settings.analyst_horizon_days()  # settings first, then the database
        telemetry_config = settings.telemetry()
        providers = None
        if telemetry_config is not None:  # ADR 0009; a short job, so everything is flushed below
            from planetary_defense.infrastructure import telemetry as otel
            from planetary_defense.infrastructure.db import connect

            providers = otel.setup(telemetry_config, "astraea-analyst")
            db = settings.db()  # the gauges, read at the final flush: the proposals this run left pending
            otel.watch_system(lambda: connect(db, connect_timeout=5, application_name="neo-analyst"))
        outcomes: list[tuple[str | None, AnalysisOutcome]] = []
        try:
            chat, missing = (None, "--rules-only") if args.rules_only else make_chat(settings)
            for owner in owners(settings):
                with open_analyst(settings, chat, missing, owner) as analyst:
                    outcomes.append((owner, analyst.analyze(today(), max_proposals=args.max_proposals,
                                                            use_llm=not args.rules_only, horizon_days=horizon,
                                                            now=datetime.now(UTC))))
        finally:
            if providers is not None:
                from planetary_defense.infrastructure import telemetry as otel

                otel.shutdown(providers)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return ExitCode.CONFIG_ERROR
    except NeoError as exc:
        logger.error("Could not read the data: %s", exc)
        return ExitCode.DATABASE_ERROR

    if not outcomes:
        logger.info("No active users have signed in yet: nothing to analyse.")
    for owner, out in outcomes:
        text = report(out)
        whose = f"User {owner}: " if owner is not None else ""
        logger.info("%s%s", whose, text.splitlines()[0])
        if args.print:
            print(f"--- user {owner}\n{text}" if owner is not None else text)
        n = notice(out)
        if n is not None and not args.no_notify:
            notifier(n)
    return ExitCode.OK


if __name__ == "__main__":
    sys.exit(main())
