"""Log output for every entry point: readable text for people, JSON lines for Cloud Run.

Cloud Logging reads a JSON line's ``severity``, so errors can be filtered and alerted on; a plain text line has
no severity at all. Each JSON line also carries the current OpenTelemetry trace and span IDs (ADR 0009), so a
log line in Cloud Logging leads to its trace in Grafana. ``LOG_FORMAT`` chooses (:meth:`Settings.log_format`).

Logs go to stderr, as before: ``neo-mcp`` speaks its protocol on stdout, so nothing else may write there.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Final, Literal

from opentelemetry import trace

from planetary_defense.config import Settings
from planetary_defense.domain.errors import ConfigError

TEXT_FORMAT: Final = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
TEXT_DATEFMT: Final = "%Y-%m-%d %H:%M:%S"


class JsonFormatter(logging.Formatter):
    """One JSON object per record: severity, message (with any traceback), logger, time, trace and span IDs."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"  # Error Reporting reads it here
        elif record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        entry: dict[str, str] = {
            "severity": record.levelname,
            "message": message,
            "logger": record.name,
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
        }
        context = trace.get_current_span().get_span_context()
        if context.is_valid:
            entry["trace_id"] = format(context.trace_id, "032x")
            entry["span_id"] = format(context.span_id, "016x")
        return json.dumps(entry, ensure_ascii=False)


def handler(kind: Literal["json", "text"]) -> logging.Handler:
    """A stderr handler with the chosen formatter."""
    out = logging.StreamHandler()
    out.setFormatter(JsonFormatter() if kind == "json" else logging.Formatter(TEXT_FORMAT, TEXT_DATEFMT))
    return out


def configure(level: str | int = "INFO", settings: Settings | None = None) -> None:
    """Set up the root logger once per process (a no-op when it already has handlers, e.g. under pytest)."""
    try:
        kind = (settings or Settings.load()).log_format()
        problem = None
    except ConfigError as exc:
        kind, problem = "text", exc
    logging.basicConfig(level=level, handlers=[handler(kind)])
    if problem is not None:
        logging.getLogger(__name__).warning("%s; logging as text", problem)
