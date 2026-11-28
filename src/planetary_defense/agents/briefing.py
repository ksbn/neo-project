"""The daily briefing agent: reads the stored data through read-only tools and writes a short briefing.

Run it with ``neo-briefing`` (or let the daily job run it after the pipeline when
``BRIEFING_ENABLED=true``). One run:

1. checks the database first, so a run never spends tokens on data it cannot read;
2. lets Claude (``claude-opus-5-5``, via the SDK's tool runner) call the tools in
   ``agents/tools.py`` and answer with a structured :class:`Briefing`;
3. renders it as Markdown into ``briefings/`` (the day's file is replaced by the newest
   run; a JSON copy sits next to it) and shows a macOS notification with the headline.

The model only reads. It cannot change data, call NASA or run commands.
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
from typing import Any, Final, Literal

import anthropic
from pydantic import BaseModel, Field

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


class Item(BaseModel):
    neo_reference_id: str = Field(description="NASA's ID of the object")
    name: str
    when: str = Field(description="The pass date (YYYY-MM-DD), or 'ongoing' for a non-pass item")
    why: str = Field(description="One sentence: what makes it worth the operator's attention")


class Briefing(BaseModel):
    headline: str = Field(description="At most about 80 characters; this becomes the notification")
    level: Literal["quiet", "watch", "warning", "critical"] = Field(
        description="Highest attention level the briefing calls for")
    summary: str = Field(description="Two or three sentences")
    items: list[Item] = Field(description="At most six, most important first; empty when the sky is quiet")
    data_health: str = Field(description="One sentence on how fresh and complete the data is")
    suggested_actions: list[str] = Field(description="Zero to three short, concrete next steps for the operator")


class BriefingError(Exception):
    """The model could not produce a briefing (refusal, no structured answer, loop limit)."""


class ExitCode(IntEnum):
    OK = 0
    CONFIG_ERROR = 1
    CLAUDE_UNAVAILABLE = 3
    DATABASE_ERROR = 4
    NO_BRIEFING = 5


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


def to_markdown(b: Briefing, today: date, now: datetime) -> str:
    lines = [f"# {b.headline}", "", f"**{LEVEL_MARK[b.level]}** · {today.isoformat()} · "
             f"written {now.astimezone(UTC):%H:%M} UTC by the ASTRAEA briefing agent", "", b.summary, ""]
    if b.items:
        lines += ["## Worth your attention", ""]
        lines += [f"- **{i.name}** (`{i.neo_reference_id}`), {i.when}: {i.why}" for i in b.items]
        lines.append("")
    if b.suggested_actions:
        lines += ["## Suggested next steps", ""] + [f"- {a}" for a in b.suggested_actions] + [""]
    lines += ["## Data", "", b.data_health, ""]
    return "\n".join(lines)


def save(b: Briefing, out_dir: Path, today: date, now: datetime) -> Path:
    """Write ``YYYY-MM-DD.md`` and ``.json``; a later run the same day replaces them."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{today.isoformat()}.md"
    path.write_text(to_markdown(b, today, now), encoding="utf-8")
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
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    open_data: DataFactory = open_postgres_data,
    make_client: Callable[[], anthropic.Anthropic] = anthropic.Anthropic,
    notifier: Callable[[Briefing], None] = notify,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        settings = settings or Settings.load()  # also loads .env, where ANTHROPIC_API_KEY can live
        if args.if_enabled and not settings.briefing_enabled():
            return ExitCode.OK
        now = clock()
        today = now.date()
        out_dir = args.out or settings.briefing_dir()
        client = make_client()
        if not has_credentials(client):  # before touching the database or spending anything
            raise ConfigError("No Claude API credentials: set ANTHROPIC_API_KEY in .env (or run `ant auth login`)")
        with open_data(settings, today, now) as data:
            data.catalog.summary(today)  # fail fast, before any tokens are spent, if the data can't be read
            briefing = write_briefing(client, data)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return ExitCode.CONFIG_ERROR
    except StorageError as exc:
        logger.error("Database error: %s", exc)
        return ExitCode.DATABASE_ERROR
    except NeoError as exc:
        logger.error("Could not read the data: %s", exc)
        return ExitCode.DATABASE_ERROR
    except anthropic.AuthenticationError:
        logger.error("Claude rejected the credentials: set ANTHROPIC_API_KEY in .env (or run `ant auth login`)")
        return ExitCode.CONFIG_ERROR
    except anthropic.RateLimitError:
        logger.error("Claude is rate limited; the next scheduled run will try again")
        return ExitCode.CLAUDE_UNAVAILABLE
    except anthropic.APIStatusError as exc:
        logger.error("Claude API error %s: %s", exc.status_code, exc.message)
        return ExitCode.CLAUDE_UNAVAILABLE
    except anthropic.APIConnectionError:
        logger.error("Could not reach the Claude API (no internet?)")
        return ExitCode.CLAUDE_UNAVAILABLE
    except anthropic.AnthropicError as exc:  # e.g. no credentials configured at all
        logger.error("Claude client error: %s", exc)
        return ExitCode.CONFIG_ERROR
    except BriefingError as exc:
        logger.error("%s", exc)
        return ExitCode.NO_BRIEFING

    path = save(briefing, out_dir, today, now)
    logger.info("Briefing (%s): %s -> %s", briefing.level, briefing.headline, path)
    if args.print:
        print(path.read_text(encoding="utf-8"))
    if not args.no_notify:
        notifier(briefing)
    return ExitCode.OK



if __name__ == "__main__":
    sys.exit(main())
