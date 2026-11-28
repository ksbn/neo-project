"""Write the briefing with Claude Code on the operator's Claude subscription (no API credits).

One non-interactive call: ``claude -p`` with the day's facts in the prompt, no tools at all,
and the :class:`Briefing` JSON Schema, so the answer comes back as validated JSON in
``structured_output``. Claude only rewrites checked facts into a briefing; it reads nothing
else and can run nothing.

Two details keep it on the subscription and honest:

* ``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` are removed from the child's environment;
  with a key present Claude Code would bill API credits instead of using the plan.
* Items naming an object that is not in the facts are dropped, so a model slip can't put an
  invented object in front of the operator.

Any failure (not installed, signed out, usage limit, timeout, bad output) raises
:class:`WriterUnavailable`; the caller then uses the rule-based briefing.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from planetary_defense.agents.facts import Facts
from planetary_defense.agents.models import Briefing

logger = logging.getLogger(__name__)

TIMEOUT_S: Final = 300
CREDIT_VARIABLES: Final = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

PROMPT: Final = """\
You write the daily briefing for ASTRAEA, a one-person planetary-defense control room that tracks \
near-Earth objects from NASA's NeoWs data. The reader is its operator: they know the domain and want \
to know, in under a minute, whether anything needs their attention and why.

Below are today's facts, already read from the database and checked. Write the briefing from them only:
- Never mention an object, number or date that is not in the facts. Quote distances in lunar \
distances (LD) and dates as YYYY-MM-DD.
- Judge, don't list. A pass at 150 LD is routine; a potentially hazardous object inside 20 LD, \
anything inside 5 LD, a watched object inside its threshold, or stale data is worth mentioning. \
When nothing stands out, say the sky is quiet; that is a good briefing.
- Predicted passes come from a two-body model that can drift by days for passes years away.
- At most six items, most important first. Summary: two or three sentences. Headline: at most 80 \
characters. Level: the highest attention the briefing calls for.

A rule-based draft is included; improve its wording and judgement, keep its facts.

FACTS:
{facts}

RULE-BASED DRAFT:
{draft}
"""


class WriterUnavailable(Exception):
    """Claude Code could not write the briefing; use the rule-based one."""


def find_claude(env: Mapping[str, str] = os.environ) -> str | None:
    """The claude binary: CLAUDE_BIN, then PATH, then the installer's default (launchd's PATH lacks it)."""
    for candidate in (env.get("CLAUDE_BIN"), shutil.which("claude"), str(Path.home() / ".local/bin/claude")):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def subscription_env(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """The child's environment without API credentials, so the call uses the Claude subscription."""
    return {k: v for k, v in env.items() if k not in CREDIT_VARIABLES}


def build_command(claude: str, prompt: str, model: str | None = None) -> list[str]:
    command = [
        claude, "-p", prompt,
        "--output-format", "json",
        "--json-schema", json.dumps(Briefing.model_json_schema()),
        "--tools", "",                 # no tools at all: the facts are in the prompt
        "--no-session-persistence",    # don't clutter the operator's session history
        "--strict-mcp-config",         # no MCP servers either
    ]
    if model:
        command += ["--model", model]
    return command


def keep_known_items(b: Briefing, known_ids: set[str]) -> Briefing:
    kept = [i for i in b.items if i.neo_reference_id in known_ids]
    if len(kept) != len(b.items):
        dropped = sorted({i.neo_reference_id for i in b.items} - known_ids)
        logger.warning("Dropped briefing items for objects not in the facts: %s", ", ".join(dropped))
    return b.model_copy(update={"items": kept[:6], "suggested_actions": b.suggested_actions[:3]})


def write_with_claude_code(
    facts: Facts,
    draft: Briefing,
    *,
    model: str | None = None,
    claude: str | None = None,
    run: Callable[..., Any] = subprocess.run,
    env: Mapping[str, str] = os.environ,
    cwd: Path | None = None,
) -> Briefing:
    binary = claude or find_claude(env)
    if binary is None:
        raise WriterUnavailable("Claude Code is not installed (or set CLAUDE_BIN)")
    prompt = PROMPT.format(facts=facts.to_json(), draft=draft.model_dump_json(indent=1))
    try:
        done = run(build_command(binary, prompt, model), capture_output=True, text=True, timeout=TIMEOUT_S,
                   env=subscription_env(env), cwd=cwd or Path.home(), check=False)
    except subprocess.TimeoutExpired as exc:
        raise WriterUnavailable(f"Claude Code did not answer within {TIMEOUT_S} s") from exc
    except OSError as exc:
        raise WriterUnavailable(f"Claude Code could not start: {exc}") from exc
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        detail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise WriterUnavailable(f"Claude Code failed (exit {done.returncode}): {detail[0][:200]}") from exc
    if reply.get("is_error") or reply.get("subtype") != "success":
        reason = str(reply.get("result") or reply.get("subtype"))[:200]
        raise WriterUnavailable(f"Claude Code reported an error: {reason}")
    try:
        briefing = Briefing.model_validate(reply.get("structured_output"))
    except ValidationError as exc:
        raise WriterUnavailable(f"Claude Code's answer did not match the briefing: {exc.errors()[:1]}") from exc
    return keep_known_items(briefing, facts.known_ids())
