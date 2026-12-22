"""OpenTelemetry wiring (ADR 0009): traces, metrics and logs over OTLP/HTTP, plus auto-instrumentation.

Used by the entry points (``neo-api``, ``neo-analyst``) when ``TELEMETRY_ENABLED`` is true; needs the optional
``telemetry`` extra. :func:`build` creates the three providers (tests pass in-memory exporters), :func:`install`
makes them global and instruments ``requests`` and ``psycopg``, :func:`instrument_app` adds FastAPI, and
:func:`shutdown` flushes everything (important for short-lived jobs). :func:`watch_system` adds the gauges for
the state of the system (data freshness, users, pending proposals).

Nothing secret leaves the process: NASA puts its key in the ``api_key`` query parameter, which the
instrumentation's own redaction doesn't cover, so :func:`redact` rewrites the URL attributes of every outgoing
request span. Headers (the Groq key, cookies) are never captured.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Final

from planetary_defense.application import metrics
from planetary_defense.config import TelemetryConfig

logger = logging.getLogger(__name__)

SECRET_PARAMS: Final = re.compile(r"(?i)([?&](?:api_key|apikey|key|token|access_token|password)=)[^&#]*")
#: Static files and the 3D page aren't worth a trace each; the API and the dashboard page are.
EXCLUDED_URLS: Final = r"\.(?:js|css|svg|png|jpg|jpeg|ico|mp4|webm|woff2?)$,/media/,/viewport\.html,/viewport-scene\.js"
URL_ATTRIBUTES: Final = ("url.full", "http.url")


def redact(url: str) -> str:
    """The URL with secret-looking query parameters replaced by ``REDACTED``."""
    return SECRET_PARAMS.sub(r"\1REDACTED", url)


#: Loggers whose records never go to the OTLP log exporter: they log *while* exporting, and feeding that back
#: in recursed (and lost the batch being exported). They still reach the normal local log output.
INTERNAL_LOGGERS: Final = ("opentelemetry", "urllib3", "requests")


class _NotTelemetryInternals(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(INTERNAL_LOGGERS)


@dataclass
class Providers:
    tracer: Any
    meter: Any
    logger: Any
    endpoint: str = ""


def build(config: TelemetryConfig, service_name: str, *, span_exporter: Any = None, metric_reader: Any = None,
          log_exporter: Any = None) -> Providers:
    """The three SDK providers, exporting over OTLP unless exporters/readers are given (tests)."""
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    # service.instance.id: one per process, so every process's counters are their own series (the "instance"
    # label). Without it, each short neo-pipeline/neo-analyst run and each new Cloud Run instance restarted the
    # same series at zero, and Prometheus can't tell a restart from no change: runs went uncounted.
    resource = Resource.create({"service.name": service_name, "service.namespace": "astraea",
                                "service.instance.id": uuid.uuid4().hex,
                                "deployment.environment.name": config.environment,
                                "service.version": _version()})
    if span_exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        span_processor: Any = BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{config.otlp_endpoint}/v1/traces",
                                                                    headers=config.headers or None))
    else:
        span_processor = SimpleSpanProcessor(span_exporter)
    tracer = TracerProvider(resource=resource)
    tracer.add_span_processor(span_processor)

    if metric_reader is None:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{config.otlp_endpoint}/v1/metrics", headers=config.headers or None),
            export_interval_millis=int(config.metric_interval_s * 1000))
    meter = MeterProvider(resource=resource, metric_readers=[metric_reader])

    if log_exporter is None:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

        log_exporter = OTLPLogExporter(endpoint=f"{config.otlp_endpoint}/v1/logs", headers=config.headers or None)
    log_provider = LoggerProvider(resource=resource)
    log_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
    return Providers(tracer, meter, log_provider, config.otlp_endpoint)


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("planetary-defense")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree without installing
        return "unknown"


def _redact_request_span(span: Any, _request: Any) -> None:
    """requests instrumentation hook: never let a key in a query string reach a span."""
    attributes = getattr(span, "attributes", None) or {}
    for name in URL_ATTRIBUTES:
        value = attributes.get(name)
        if isinstance(value, str):
            span.set_attribute(name, redact(value))


def install(providers: Providers, *, log_level: int = logging.INFO) -> None:
    """Make the providers global, ship log records, and instrument requests and psycopg."""
    from opentelemetry import metrics, trace
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor

    # Stable HTTP semantic conventions (http.server.request.duration in seconds, url.full, ...); the
    # instrumentations read this variable themselves, so it has to be set before they start.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
    trace.set_tracer_provider(providers.tracer)
    metrics.set_meter_provider(providers.meter)
    set_logger_provider(providers.logger)
    handler = LoggingHandler(level=log_level, logger_provider=providers.logger)
    handler.addFilter(_NotTelemetryInternals())
    logging.getLogger().addHandler(handler)
    # The OTLP exporters send with `requests` too: never trace the export calls themselves.
    excluded = re.escape(providers.endpoint) if providers.endpoint else None
    RequestsInstrumentor().instrument(tracer_provider=providers.tracer, meter_provider=providers.meter,
                                      request_hook=_redact_request_span, excluded_urls=excluded)
    PsycopgInstrumentor().instrument(tracer_provider=providers.tracer, meter_provider=providers.meter,
                                     enable_commenter=False)
    logger.info("Telemetry on: traces, metrics and logs over OTLP")


def instrument_app(app: Any, providers: Providers) -> None:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, tracer_provider=providers.tracer, meter_provider=providers.meter,
                                       excluded_urls=EXCLUDED_URLS)


def shutdown(providers: Providers) -> None:
    """Flush and stop all three providers; safe to call more than once."""
    for provider in (providers.tracer, providers.meter, providers.logger):
        try:
            provider.shutdown()
        except Exception as exc:  # noqa: BLE001 - shutting down must never fail the app
            logger.warning("Telemetry shutdown: %s", exc)


def watch_system(open_connection: Callable[[], AbstractContextManager[Any]], *,
                 idle_aware: bool = False) -> metrics.SystemGauges:
    """Report the system state gauges from this process, read through ``open_connection`` when metrics export."""
    from planetary_defense.infrastructure.repository import read_system_state

    def read() -> metrics.SystemState:
        with open_connection() as conn:
            return read_system_state(conn)

    gauges = metrics.SystemGauges(read, idle_aware=idle_aware)
    metrics.watch_system(gauges)
    return gauges


def setup(config: TelemetryConfig, service_name: str) -> Providers:
    """build + install, for the entry points."""
    providers = build(config, service_name)
    install(providers)
    return providers
