"""The daily briefing: what happened, what is coming, and whether the data can be trusted.

Run it with ``neo-briefing`` (or let the daily job run it after the pipeline when
``BRIEFING_ENABLED=true``). One run:

1. gathers the day's facts through the read-only tools in ``agents/tools.py``
   (``agents/facts.py``); if the data can't be read, nothing else happens;
2. builds the free, rule-based briefing from them (always available);
3. if ``BRIEFING_WRITER`` asks for it, lets Claude write the briefing instead:
   ``claude-code`` (one call through Claude Code on the operator's Claude subscription,
   ``agents/claude_code.py``) or ``api`` (an agent on the Claude API with the tools,
   billed per token). If that fails for any reason, the rule-based briefing is used;
4. writes ``briefings/YYYY-MM-DD.md`` (+ ``.json``), noting who wrote it, and shows a macOS
   notification with the headline.

No writer can change data, call NASA or run commands.
"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, Final

import anthropic

from planetary_defense.agents.claude_code import WriterUnavailable, write_with_claude_code
from planetary_defense.agents.facts import Facts, FactsUnavailable, gather_facts, rule_briefing
from planetary_defense.agents.models import Briefing
from planetary_defense.agents.tools import BriefingData, build_tools
from planetary_defense.application.catalog_service import CatalogService
from planetary_defense.config import Settings
from planetary_defense.domain.anomaly_rules import default_rules
from planetary_defense.domain.errors import ConfigError, NeoError, StorageError

logger = logging.getLogger("briefing")

MODEL: Final = "claude-opus-5-5"
MAX_ITERATIONS: Final = 12  # a briefing needs a handful of tool calls; this bounds a confused loop

SYSTEM_PROMPT: Final = """\
You write the daily briefing for ASTRAEA, a one-person planetary-defense control room that tracks \
near-Earth objects from NASA's NeoWs data. Your reader is its operator: they know the domain and \
want to know, in under a minute, whether anything needs their attention and why.

How to work:
- Use the tools to look at the data before writing. Start with get_summary and get_pipeline_status; \
then look at what deserves attention: alerted objects, predicted passes in the next 30 days \
(list_upcoming_passes), and the watchlist. Open an object with get_object only when you will mention it.
- Report only what the tools returned. Never invent objects, numbers or dates. If a tool fails or the \
data is stale, say so plainly; that is part of the briefing.
- Distances are in lunar distances (LD, 1 LD is the Moon's distance) unless you say otherwise. \
Give dates as YYYY-MM-DD.
- Judge, don't list. A pass at 150 LD is routine even if it happened today; a potentially hazardous \
object inside 20 LD, anything inside 5 LD, an alert on a watched object, or a failed sync is worth \
mentioning. When nothing stands out, say the sky is quiet; that is a good briefing.
- Predicted passes years away come from a two-body orbit model that can drift by days; mention only \
the next 30 days in detail unless something later is exceptional.
- Watchlist entries carry an alert threshold in LD: call out any watched object with a recorded or \
predicted pass inside its threshold.

Your final answer is the briefing itself, in the required structure. Keep the summary to two or three \
sentences and at most six items, most important first.\
"""


class BriefingError(Exception):
    """The model could not produce a briefing (refusal, no structured answer, loop limit)."""


class ExitCode(IntEnum):
    OK = 0
    CONFIG_ERROR = 1
    DATABASE_ERROR = 4


# --------------------------------------------------------------------------- #
# The agent run
# --------------------------------------------------------------------------- #


def write_briefing(client: anthropic.Anthropic, data: BriefingData) -> Briefing:
    """Let Claude read the data through the tools and answer with a structured briefing."""
    runner = client.beta.messages.tool_runner(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,  # stable text only, so it caches; the date goes in the user turn
        tools=build_tools(data),
        messages=[{"role": "user", "content": f"Today is {data.today.isoformat()} "
                                              f"({data.now.astimezone(UTC):%H:%M} UTC). Write today's briefing."}],
        output_format=Briefing,
        output_config={"effort": "medium"},
        max_iterations=MAX_ITERATIONS,
        cache_control={"type": "ephemeral"},
        # If Claude Opus 5.5 declines, the API retries the same request on a suitable model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    message = runner.until_done()
    if message.stop_reason == "refusal":
        raise BriefingError("Claude declined to write the briefing")
    if message.stop_reason == "tool_use":
        raise BriefingError(f"The briefing did not finish within {MAX_ITERATIONS} steps")
    parsed = getattr(message, "parsed_output", None)
    if not isinstance(parsed, Briefing):
        raise BriefingError(f"No structured briefing came back (stop reason: {message.stop_reason})")
    return parsed


# --------------------------------------------------------------------------- #
# Rendering and delivery
# --------------------------------------------------------------------------- #

LEVEL_MARK: Final = {"quiet": "○ Quiet", "watch": "◐ Watch", "warning": "◑ Warning", "critical": "● Critical"}


def to_markdown(b: Briefing, today: date, now: datetime, written_by: str = "rules") -> str:
    lines = [f"# {b.headline}", "", f"**{LEVEL_MARK[b.level]}** · {today.isoformat()} · "
             f"{now.astimezone(UTC):%H:%M} UTC · written by {written_by}", "", b.summary, ""]
    if b.items:
        lines += ["## Worth your attention", ""]
        lines += [f"- **{i.name}** (`{i.neo_reference_id}`), {i.when}: {i.why}" for i in b.items]
        lines.append("")
    if b.suggested_actions:
        lines += ["## Suggested next steps", ""] + [f"- {a}" for a in b.suggested_actions] + [""]
    lines += ["## Data", "", b.data_health, ""]
    return "\n".join(lines)


def save(b: Briefing, out_dir: Path, today: date, now: datetime, written_by: str = "rules") -> Path:
    """Write ``YYYY-MM-DD.md`` and ``.json``; a later run the same day replaces them."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{today.isoformat()}.md"
    path.write_text(to_markdown(b, today, now, written_by), encoding="utf-8")
    path.with_suffix(".json").write_text(b.model_dump_json(indent=2), encoding="utf-8")
    return path


def notify(b: Briefing, run: Callable[..., Any] = subprocess.run) -> None:
    """A macOS notification with the headline. Best effort: never fails the briefing."""
    if sys.platform != "darwin":
        return
    script = ['on run argv', 'display notification (item 1 of argv) with title "ASTRAEA" subtitle (item 2 of argv)',
              'end run']
    args = ["osascript"] + [arg for line in script for arg in ("-e", line)] + ["--", b.headline, LEVEL_MARK[b.level]]
    try:  # the texts go in as arguments, never into the script, so no quoting can break it
        run(args, check=False, timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not show the notification: %s", exc)


# --------------------------------------------------------------------------- #
# Wiring (the composition root for the agent)
# --------------------------------------------------------------------------- #

DataFactory = Callable[[Settings, date, datetime], AbstractContextManager[BriefingData]]


@contextmanager
def open_postgres_data(settings: Settings, today: date, now: datetime) -> Iterator[BriefingData]:
    from planetary_defense.infrastructure.catalog_repository import ObjectRepository, WatchlistRepository
    from planetary_defense.infrastructure.db import connect
    from planetary_defense.infrastructure.repository import (
        AsteroidRepository,
        IngestionRunRepository,
        OrbitRepository,
    )

    with connect(settings.db(), connect_timeout=5, application_name="neo-briefing") as conn:
        orbits = OrbitRepository(conn)
        catalog = CatalogService(ObjectRepository(conn), AsteroidRepository(conn), orbits, WatchlistRepository(conn))
        yield BriefingData(catalog=catalog, runs=IngestionRunRepository(conn), upcoming=orbits,
                           rules=default_rules(settings.alert_thresholds()), today=today, now=now)


def has_credentials(client: Any) -> bool:
    """Whether the SDK resolved any credentials (API key, auth token, or an `ant auth login` profile).

    Without them the SDK raises a bare TypeError while building the first request.
    """
    return any(getattr(client, name, None) is not None for name in ("api_key", "auth_token", "credentials"))


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Write the ASTRAEA daily briefing with Claude.")
    parser.add_argument("--if-enabled", action="store_true",
                        help="Do nothing unless BRIEFING_ENABLED is true (used by the daily job).")
    parser.add_argument("--out", type=Path, help="Folder for the briefings (default: BRIEFING_DIR or ./briefings).")
    parser.add_argument("--no-notify", action="store_true", help="Don't show a macOS notification.")
    parser.add_argument("--print", action="store_true", help="Also print the briefing.")
    parser.add_argument("--writer", choices=WRITERS,
                        help="Who writes it: rules (free), claude-code (your Claude subscription) or api "
                             "(Claude API credits). Default: BRIEFING_WRITER, else rules.")
    return parser.parse_args(argv)


WRITERS: Final = ("rules", "claude-code", "api")


def choose_writer(
    writer: str, facts: Facts, draft: Briefing, data: BriefingData, settings: Settings,
    make_client: Callable[[], anthropic.Anthropic], claude_code: Callable[..., Briefing],
) -> tuple[Briefing, str]:
    """The briefing and who wrote it; any model failure falls back to the rule-based draft."""
    try:
        if writer == "claude-code":
            written = claude_code(facts, draft, model=settings.briefing_claude_model())
            return written, "Claude (Claude Code subscription)"
        if writer == "api":
            client = make_client()
            if not has_credentials(client):
                raise WriterUnavailable("no Claude API credentials (ANTHROPIC_API_KEY or `ant auth login`)")
            return write_briefing(client, data), f"Claude API ({MODEL})"
    except (WriterUnavailable, BriefingError) as exc:
        logger.warning("Claude could not write the briefing, using the rules instead: %s", exc)
        return draft, f"rules (Claude unavailable: {exc})"
    except anthropic.AnthropicError as exc:  # API errors: auth, rate limit, connection, ...
        logger.warning("Claude API error, using the rules instead: %s", type(exc).__name__)
        return draft, f"rules (Claude API error: {type(exc).__name__})"
    return draft, "rules"


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    open_data: DataFactory = open_postgres_data,
    make_client: Callable[[], anthropic.Anthropic] = anthropic.Anthropic,
    claude_code: Callable[..., Briefing] = write_with_claude_code,
    notifier: Callable[[Briefing], None] = notify,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        settings = settings or Settings.load()
        if args.if_enabled and not settings.briefing_enabled():
            return ExitCode.OK
        writer = args.writer or settings.briefing_writer()
        now = clock()
        today = now.date()
        out_dir = args.out or settings.briefing_dir()
        with open_data(settings, today, now) as data:
            facts = gather_facts(data)  # nothing else runs if the data can't be read
            draft = rule_briefing(facts)
            briefing, written_by = choose_writer(writer, facts, draft, data, settings, make_client, claude_code)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return ExitCode.CONFIG_ERROR
    except (StorageError, FactsUnavailable) as exc:
        logger.error("Could not read the data: %s", exc)
        return ExitCode.DATABASE_ERROR
    except NeoError as exc:
        logger.error("Could not read the data: %s", exc)
        return ExitCode.DATABASE_ERROR

    path = save(briefing, out_dir, today, now, written_by)
    logger.info("Briefing (%s, by %s): %s -> %s", briefing.level, written_by, briefing.headline, path)
    if args.print:
        print(path.read_text(encoding="utf-8"))
    if not args.no_notify:
        notifier(briefing)
    return ExitCode.OK

if __name__ == "__main__":
    sys.exit(main())
