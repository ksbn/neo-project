"""Errors the MCP tools return (ADR 0010): one shape, the REST API's codes, and a way forward.

Every failed call is an ``isError`` result whose text and ``structuredContent`` are the same object::

    {"error": {"code": "INVALID_ARGUMENTS", "message": "...", "field": "sort",
               "fix": "Use one of: newest_pass, closest, ...", "retryable": false}}

* ``code``: the REST API's error codes where one fits (``NOT_FOUND``, ``ALREADY_WATCHED``, ``STORAGE_UNAVAILABLE``,
  ...), plus a few for agents (``INVALID_ARGUMENTS``, ``AMBIGUOUS_OBJECT``, ``UNKNOWN_TOOL``).
* ``fix``: what to do next, in one sentence; ``choices`` when the answer is "pick one of these".
* ``retryable`` / ``retry_after_s``: whether calling again unchanged can work (the database was busy) or not.
* ``incident``: for a bug, an ID also written to the server log with the traceback, so the operator can find it.

Invalid arguments are translated from pydantic's text (type codes, regular expressions, a docs link) into one
plain line with an example and, for a wrong choice, the closest valid one. Nothing from the database driver or
an unexpected exception reaches the model.
"""

from __future__ import annotations

import difflib
import logging
import secrets
from dataclasses import dataclass
from dataclasses import field as dc_field  # AgentError has an attribute named `field`
from typing import Any, Final, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from planetary_defense.domain.errors import (
    AccessRevoked,
    AlreadyWatched,
    IdempotencyKeyReused,
    InvalidTransition,
    LlmUnavailable,
    NeoError,
    NotFound,
    StorageError,
    UnknownObject,
)
from planetary_defense.mcp_server.views import View

logger = logging.getLogger(__name__)

Code = Literal["INVALID_ARGUMENTS", "AMBIGUOUS_OBJECT", "UNKNOWN_TOOL", "NOT_FOUND", "UNKNOWN_OBJECT",
               "ALREADY_WATCHED", "INVALID_TRANSITION", "IDEMPOTENCY_KEY_REUSED", "LLM_UNAVAILABLE",
               "ACCESS_REVOKED", "STORAGE_UNAVAILABLE", "INTERNAL_ERROR"]
STORAGE_RETRY_AFTER_S: Final = 5  # as the REST API's Retry-After
MAX_ECHO: Final = 40

#: Words agents reach for that aren't the field's choices: what to use instead.
SYNONYMS: Final[dict[str, str]] = {
    "high": "warning", "medium": "watch", "low": "info", "severe": "critical", "urgent": "critical",
    "newest": "newest_pass", "latest": "newest_pass", "recent": "newest_pass", "oldest": "oldest_pass",
    "nearest": "closest", "distance": "closest", "biggest": "largest", "size": "largest", "velocity": "fastest",
}
#: Plain descriptions for fields whose format is a pattern.
FORMATS: Final[dict[str, str]] = {
    "tags": 'lowercase words joined by dashes, at most 24 characters, e.g. "close-pass"',
    "proposal_id": "a 36-character proposal_id from list_watchlist_proposals or get_situation_report",
}
DATE_FIELDS: Final = {"passed_from", "passed_to"}


class ErrorBody(View):
    code: Code
    message: str
    field: str | None = None
    fix: str | None = None
    choices: list[str] | None = None
    retryable: bool = False
    retry_after_s: int | None = None
    incident: str | None = None


class ErrorView(View):
    error: ErrorBody


@dataclass(eq=False)  # exceptions stay hashable
class AgentError(ToolError):
    """An anticipated failure, raised from a tool (a ``ToolError``, so the SDK treats it as one)."""

    code: Code
    message: str
    fix: str | None = None
    field: str | None = None
    choices: list[str] = dc_field(default_factory=list)
    retryable: bool = False

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def body(self) -> ErrorBody:
        return ErrorBody(code=self.code, message=self.message, field=self.field, fix=self.fix,
                         choices=self.choices or None, retryable=self.retryable,
                         retry_after_s=STORAGE_RETRY_AFTER_S if self.retryable else None)


def from_domain(exc: Exception) -> AgentError | None:
    """A project error as what the agent should know and do; None if it isn't one."""
    match exc:
        case NotFound():
            return AgentError("NOT_FOUND", str(exc), "Find it with search_objects (by name).")
        case UnknownObject():
            return AgentError("UNKNOWN_OBJECT", str(exc), "Only ingested objects can be watched; find them with "
                                                          "search_objects.")
        case AlreadyWatched():
            return AgentError("ALREADY_WATCHED", str(exc), "Its settings change through an update proposal "
                                                           "(run_watchlist_analyst) or in the dashboard.")
        case InvalidTransition():
            return AgentError("INVALID_TRANSITION", str(exc), "Check its status with list_watchlist_proposals.")
        case AccessRevoked():
            return AgentError("ACCESS_REVOKED", str(exc), "Tell the user: they must be on ASTRAEA's list and active, "
                                                          "then connect this agent again.")
        case IdempotencyKeyReused():
            return AgentError("IDEMPOTENCY_KEY_REUSED", str(exc))
        case LlmUnavailable():
            return AgentError("LLM_UNAVAILABLE", f"The LLM provider is unavailable ({exc}).",
                              "Retry later, or call again with use_llm=false for rule-based proposals.",
                              retryable=True)
        case StorageError():
            return AgentError("STORAGE_UNAVAILABLE", "ASTRAEA's database is unavailable right now.",
                              "Retry in a few seconds; if it persists, tell the user.", retryable=True)
        case ValueError():
            return AgentError("INVALID_ARGUMENTS", f"Invalid arguments: {exc}.")
        case NeoError():
            return AgentError("STORAGE_UNAVAILABLE", f"This data is unavailable right now ({type(exc).__name__}).",
                              "Retry later; if it persists, tell the user.", retryable=True)
    return None


# --------------------------------------------------------------------------- invalid arguments


def _echo(value: Any) -> str:
    text = str(value)
    return f'"{text[:MAX_ECHO]}…"' if len(text) > MAX_ECHO else f'"{text}"'


def _choices(ctx: dict[str, Any]) -> list[str]:
    expected = str(ctx.get("expected", ""))
    return [part.strip(" '") for part in expected.replace(" or ", ",").split(",") if part.strip(" '")]


def _suggest(value: Any, choices: list[str]) -> str | None:
    text = str(value).strip().lower()
    if SYNONYMS.get(text) in choices:
        return SYNONYMS[text]
    close = difflib.get_close_matches(text, choices, n=1, cutoff=0.6)
    return close[0] if close else None


def _one(err: Any) -> tuple[str, str, str | None, list[str]]:
    """(field, message, fix, choices) for one pydantic error, in plain words."""
    loc = [str(p) for p in err.get("loc", ())]
    where = ".".join(loc) or "arguments"
    name = loc[0] if loc else where
    kind, ctx, value = err.get("type", ""), err.get("ctx") or {}, err.get("input")
    if kind == "missing":
        return where, f"{where} is required.", None, []
    if kind in ("literal_error", "enum"):
        choices = _choices(ctx)
        hint = _suggest(value, choices)
        fix = f'Use "{hint}".' if hint else f"Use one of: {', '.join(choices)}."
        return where, f"{where} can't be {_echo(value)}.", fix, choices
    if kind in ("less_than_equal", "less_than", "greater_than_equal", "greater_than"):
        bound = next(iter(ctx.values()), None)
        words = {"less_than_equal": "at most", "less_than": "below", "greater_than_equal": "at least",
                 "greater_than": "above"}[kind]
        return where, f"{where} must be {words} {bound} (got {value}).", None, []
    if kind.startswith(("date_", "datetime_")):
        fix = ("For a window relative to today use passed_within_days." if name in DATE_FIELDS else None)
        return where, f"{where} must be a date like 2026-12-05 (got {_echo(value)}).", fix, []
    if kind == "string_pattern_mismatch":
        wanted = FORMATS.get(name, "the documented format")
        return where, f"{where} must be {wanted} (got {_echo(value)}).", None, []
    if kind in ("string_too_long", "too_long"):
        limit = ctx.get("max_length")
        return where, f"{where} is too long (at most {limit}).", None, []
    if kind in ("string_too_short", "too_short"):
        return where, f"{where} is too short.", None, []
    if kind.startswith("bool"):
        return where, f"{where} must be true or false (got {_echo(value)}).", None, []
    if kind.startswith("int"):
        return where, f"{where} must be a whole number (got {_echo(value)}).", None, []
    if kind.startswith("float"):
        return where, f"{where} must be a number (got {_echo(value)}).", None, []
    return where, f"{where}: {err.get('msg', 'invalid')}.", None, []


def from_validation(exc: ValidationError) -> AgentError:
    """Every rejected argument in one plain error (the first one's field and choices, if any)."""
    parts = [_one(e) for e in exc.errors()[:3]]
    first_field, _, _, first_choices = parts[0]
    message = " ".join(p[1] for p in parts)
    fixes = " ".join(p[2] for p in parts if p[2])
    return AgentError("INVALID_ARGUMENTS", message, fixes or None, first_field, first_choices)


# --------------------------------------------------------------------------- one result shape


def as_result(error: ErrorBody) -> CallToolResult:
    view = ErrorView(error=error)
    return CallToolResult(content=[TextContent(type="text", text=view.text())],
                          structured_content=view.model_dump(mode="json", exclude_none=True), is_error=True)


def classify(exc: BaseException, tool: str, known_tools: list[str]) -> ErrorBody:
    """Whatever a tool call raised, as the error body the agent reads; bugs are logged with an incident ID."""
    cause = exc.__cause__
    if isinstance(cause, AgentError):
        return cause.body()
    if isinstance(cause, ValidationError):
        return from_validation(cause).body()
    if isinstance(exc, ToolError) and str(exc).startswith("Unknown tool"):
        hint = difflib.get_close_matches(tool, known_tools, n=1, cutoff=0.5)
        return ErrorBody(code="UNKNOWN_TOOL", message=f"There is no tool {_echo(tool)}.",
                         fix=f'Use "{hint[0]}".' if hint else "Use one of the listed tools.", choices=known_tools)
    domain = from_domain(cause) if isinstance(cause, Exception) else None
    if domain is not None:
        return domain.body()
    incident = secrets.token_hex(4)
    logger.error("MCP tool %s failed unexpectedly [incident %s]", tool, incident, exc_info=cause or exc)
    return ErrorBody(code="INTERNAL_ERROR", message=f"Something went wrong inside ASTRAEA (incident {incident}).",
                     fix="Tell the user, with the incident ID; retrying the same call is unlikely to help.",
                     incident=incident)
