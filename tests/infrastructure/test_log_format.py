"""Log output: JSON lines with a severity for Cloud Run, readable text everywhere else."""

from __future__ import annotations

import io
import json
import logging

import pytest
from opentelemetry import trace
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from planetary_defense.config import Settings
from planetary_defense.domain.errors import ConfigError
from planetary_defense.infrastructure import log_format


def emit(kind: str, level: int, message: str, *args: object, exc: bool = False) -> str:
    """What one record looks like through the handler for ``kind``."""
    out = io.StringIO()
    handler = log_format.handler(kind)  # type: ignore[arg-type]
    handler.setStream(out)  # type: ignore[attr-defined]
    logger = logging.getLogger(f"test.log_format.{kind}")
    logger.propagate, logger.handlers = False, [handler]
    logger.setLevel(logging.DEBUG)
    try:
        if exc:
            try:
                raise ValueError("boom")
            except ValueError:
                logger.exception(message, *args)
        else:
            logger.log(level, message, *args)
    finally:
        logger.handlers = []
    return out.getvalue()


@pytest.mark.parametrize(("level", "severity"), [(logging.DEBUG, "DEBUG"), (logging.INFO, "INFO"),
                                                 (logging.WARNING, "WARNING"), (logging.ERROR, "ERROR"),
                                                 (logging.CRITICAL, "CRITICAL")])
def test_a_json_line_carries_the_severity_cloud_logging_reads(level, severity):
    entry = json.loads(emit("json", level, "Applied %d of %d", 2, 3))
    assert entry["severity"] == severity
    assert entry["message"] == "Applied 2 of 3"
    assert entry["logger"] == "test.log_format.json"
    assert entry["time"].endswith("+00:00")
    assert "trace_id" not in entry  # no span, no IDs


def test_one_record_is_exactly_one_line_even_with_a_traceback():
    out = emit("json", logging.ERROR, "Unhandled error [%s]", "abc123", exc=True)
    assert out.count("\n") == 1  # Cloud Logging would split a multi-line record into many entries
    entry = json.loads(out)
    assert entry["severity"] == "ERROR"
    assert entry["message"].startswith("Unhandled error [abc123]\nTraceback")
    assert "ValueError: boom" in entry["message"]


def test_a_json_line_names_the_trace_it_was_logged_in():
    context = SpanContext(trace_id=0x5B8EFFF798038103D269B633813FC60C, span_id=0x51F5C25F2E6E0A4D, is_remote=False,
                          trace_flags=TraceFlags(TraceFlags.SAMPLED))
    with trace.use_span(NonRecordingSpan(context)):
        entry = json.loads(emit("json", logging.INFO, "inside a request"))
    assert entry["trace_id"] == "5b8efff798038103d269b633813fc60c"
    assert entry["span_id"] == "51f5c25f2e6e0a4d"


def test_text_stays_as_it_was_for_people():
    line = emit("text", logging.WARNING, "Could not count stored asteroids")
    assert "WARNING" in line and "test.log_format.text: Could not count stored asteroids" in line
    with pytest.raises(json.JSONDecodeError):
        json.loads(line)


@pytest.mark.parametrize(("env", "expected"), [
    ({}, "text"),
    ({"K_SERVICE": "astraea"}, "json"),  # Cloud Run sets K_SERVICE
    ({"K_SERVICE": "astraea", "LOG_FORMAT": "text"}, "text"),
    ({"LOG_FORMAT": " JSON "}, "json"),
    ({"LOG_FORMAT": ""}, "text"),
])
def test_log_format_is_json_on_cloud_run_unless_chosen(env, expected):
    assert Settings(env).log_format() == expected


def test_an_unknown_log_format_is_a_config_error():
    with pytest.raises(ConfigError, match="LOG_FORMAT must be json or text"):
        Settings({"LOG_FORMAT": "xml"}).log_format()


def test_a_bad_log_format_never_stops_a_process_it_logs_as_text(caplog):
    caplog.set_level(logging.WARNING)
    log_format.configure("INFO", Settings({"LOG_FORMAT": "xml"}))  # root already has pytest's handlers: no-op
    assert "LOG_FORMAT must be json or text, got 'xml'; logging as text" in caplog.text
