"""OpenTelemetry (ADR 0009) with in-memory exporters: what would be sent to Grafana, and what never is."""

from __future__ import annotations

import http.server
import json
import logging
import threading
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
import requests
import responses
from fastapi.testclient import TestClient

from planetary_defense.api.app import create_app
from planetary_defense.api.errors import RateLimiter
from planetary_defense.application import metrics
from planetary_defense.application.metrics import SystemGauges, SystemState
from planetary_defense.cli import ExitCode
from planetary_defense.config import LlmConfig, Settings, TelemetryConfig, parse_otlp_headers
from planetary_defense.domain.errors import ConfigError, LlmUnavailable
from planetary_defense.infrastructure import telemetry as otel
from planetary_defense.infrastructure.llm import HttpLlmClient
from planetary_defense.infrastructure.repository import AsteroidRepository, read_system_state

from ..application.test_system_gauges import STATE
from ..fakes import InMemoryStore
from ..test_cli import ENV, FEED, run, week_feed
from .conftest import NEAR, TODAY
from .test_analyst_agent import ScriptedChat, decide, item

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402


class Captured:
    def __init__(self) -> None:
        self.spans, self.reader, self.logs = InMemorySpanExporter(), InMemoryMetricReader(), InMemoryLogRecordExporter()

    def clear(self) -> None:
        self.spans.clear()
        self.logs.clear()

    def metric(self, name: str) -> dict[tuple[tuple[str, Any], ...], float]:
        """Cumulative value per attribute set (sum for counters, count for histograms)."""
        out: dict[tuple[tuple[str, Any], ...], float] = {}
        data = self.reader.get_metrics_data()
        for rm in data.resource_metrics if data else ():
            for sm in rm.scope_metrics:
                for m in sm.metrics:
                    if m.name != name:
                        continue
                    for point in m.data.data_points:
                        value = getattr(point, "value", None)
                        total = value if value is not None else getattr(point, "count", 0)  # histograms: count
                        out[tuple(sorted((point.attributes or {}).items()))] = total
        return out

    def attribute_values(self) -> list[str]:
        return [str(v) for s in self.spans.get_finished_spans() for v in (s.attributes or {}).values()]


@pytest.fixture(scope="session")
def captured() -> Iterator[Captured]:
    """The real SDK, installed once for this module's tests, exporting to memory instead of OTLP."""
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor

    c = Captured()
    providers = otel.build(TelemetryConfig(), "astraea-test", span_exporter=c.spans, metric_reader=c.reader,
                           log_exporter=c.logs)
    otel.install(providers)
    c.providers = providers  # type: ignore[attr-defined]
    try:
        yield c
    finally:
        RequestsInstrumentor().uninstrument()
        PsycopgInstrumentor().uninstrument()
        logging.getLogger().handlers = [h for h in logging.getLogger().handlers
                                        if type(h).__name__ != "LoggingHandler"]


@pytest.fixture
def otel_c(captured: Captured) -> Captured:
    captured.clear()
    return captured


# --------------------------------------------------------------------------- settings and redaction


def test_telemetry_is_off_unless_enabled_and_validated():
    assert Settings({}).telemetry() is None
    config = Settings({"TELEMETRY_ENABLED": "true"}).telemetry()
    assert config == TelemetryConfig("http://localhost:4318", "local", 10.0)
    assert Settings({"TELEMETRY_ENABLED": "1", "TELEMETRY_OTLP_ENDPOINT": "http://otel:4318/"}).telemetry() == \
        TelemetryConfig("http://otel:4318", "local", 10.0)
    for bad in ({"TELEMETRY_OTLP_ENDPOINT": "otel:4318"}, {"TELEMETRY_METRIC_INTERVAL_S": "0"}):
        with pytest.raises(ConfigError):
            Settings({"TELEMETRY_ENABLED": "true", **bad}).telemetry()


@pytest.mark.parametrize(("url", "expected"), [
    ("https://api.nasa.gov/neo/rest/v1/feed?start_date=2026-12-01&api_key=SECRET1",
     "https://api.nasa.gov/neo/rest/v1/feed?start_date=2026-12-01&api_key=REDACTED"),
    ("https://api.nasa.gov/neo/rest/v1/neo/2524522?api_key=SECRET1",
     "https://api.nasa.gov/neo/rest/v1/neo/2524522?api_key=REDACTED"),
    ("https://x.example/a?token=abc&page=2", "https://x.example/a?token=REDACTED&page=2"),
    ("https://api.groq.com/openai/v1/chat/completions", "https://api.groq.com/openai/v1/chat/completions"),
])
def test_secret_query_parameters_are_redacted(url, expected):
    assert otel.redact(url) == expected


@responses.activate
def test_the_nasa_key_never_reaches_a_span(otel_c):
    responses.get("https://api.nasa.gov/neo/rest/v1/feed", json={"near_earth_objects": {}})
    requests.get("https://api.nasa.gov/neo/rest/v1/feed",
                 params={"start_date": "2026-12-01", "api_key": "SECRET-KEY-42"}, timeout=5)
    spans = otel_c.spans.get_finished_spans()
    assert spans, "the outgoing request was traced"
    assert not any("SECRET-KEY-42" in v for v in otel_c.attribute_values())
    assert any("api_key=REDACTED" in v for v in otel_c.attribute_values())


# --------------------------------------------------------------------------- our metrics and spans


def test_an_analysis_run_is_traced_and_measured(seeded, otel_c):
    def policy(turn_no: int, ids: list[str], _m: list[dict[str, Any]]):
        return [decide(*[item(i) for i in ids])] if turn_no == 0 else "done"

    app = create_app(lambda: nullcontext(seeded), today=lambda: TODAY, llm=ScriptedChat(policy),
                     read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000))
    before = otel_c.metric("astraea.analysis.runs").get((("fallback", False), ("source", "agent")), 0)
    body = TestClient(app).post("/api/v1/watchlist-proposals/analyze", json={}).json()
    assert body["source"] == "agent"
    assert otel_c.metric("astraea.analysis.runs")[(("fallback", False), ("source", "agent"))] == before + 1
    written = otel_c.metric("astraea.analysis.proposals")
    assert written[(("kind", "watch"), ("source", "agent"), ("status", "pending"))] >= 3
    assert otel_c.metric("astraea.agent.turns")
    names = [s.name for s in otel_c.spans.get_finished_spans()]
    assert "watchlist_analyst.analyze" in names and "agent.turn" in names and "agent.tool" in names
    run = next(s for s in otel_c.spans.get_finished_spans() if s.name == "watchlist_analyst.analyze")
    assert run.attributes["astraea.source"] == "agent" and run.attributes["astraea.created"] == 3
    def system(span: Any) -> Any:
        attributes = span.attributes or {}
        return attributes.get("db.system.name", attributes.get("db.system"))

    sql = [s for s in otel_c.spans.get_finished_spans() if system(s) == "postgresql"]
    assert sql, "database queries are traced"
    assert not any(NEAR in str((s.attributes or {}).get("db.statement", "")) for s in sql)  # parameters aren't recorded


@responses.activate
def test_llm_requests_are_counted_by_outcome_with_latency_and_tokens(otel_c):
    url = "https://api.groq.com/openai/v1/chat/completions"
    responses.post(url, json={"choices": [{"message": {"content": "ok"}}],
                              "usage": {"prompt_tokens": 120, "completion_tokens": 30}})
    for _ in range(3):
        responses.post(url, status=429)
    client = HttpLlmClient(LlmConfig("groq", "m", api_key="k", max_retries=2), sleep=lambda _s: None)
    before = otel_c.metric("astraea.llm.tokens")
    client.chat([{"role": "user", "content": "hi"}], [])
    with pytest.raises(LlmUnavailable):
        client.chat([{"role": "user", "content": "hi"}], [])
    requests_by = otel_c.metric("astraea.llm.requests")
    assert requests_by[(("outcome", "ok"), ("provider", "groq"))] >= 1
    assert requests_by[(("outcome", "rate_limited"), ("provider", "groq"))] >= 1
    tokens = otel_c.metric("astraea.llm.tokens")
    prompt = (("provider", "groq"), ("type", "prompt"))
    assert tokens[prompt] - before.get(prompt, 0) == 120
    assert otel_c.metric("astraea.llm.duration")[(("outcome", "ok"), ("provider", "groq"))] >= 1


def change(after: dict, before: dict, *attributes: tuple[str, Any]) -> float:
    key = tuple(sorted(attributes))
    return after.get(key, 0) - before.get(key, 0)


PIPELINE_METRICS = ("astraea.pipeline.runs", "astraea.pipeline.duration", "astraea.pipeline.objects",
                    "astraea.pipeline.alerts")


@responses.activate
def test_a_pipeline_run_is_measured(conn, otel_c):
    responses.get(FEED, json=week_feed(date(2026, 11, 1), "m"))  # 7 new asteroids, each passing at 11.9 LD
    store = lambda settings: nullcontext(AsteroidRepository(conn))  # noqa: E731
    before = {name: otel_c.metric(name) for name in PIPELINE_METRICS}

    code = run(["--start", "2026-11-01", "--end", "2026-11-07"], env={**ENV, "ALERT_WATCH_LD": "12"}, open_store=store)

    assert code == ExitCode.OK
    after = {name: otel_c.metric(name) for name in PIPELINE_METRICS}
    runs, duration, objects, alerts = (after[n] for n in PIPELINE_METRICS)
    assert change(runs, before["astraea.pipeline.runs"], ("outcome", "ok")) == 1
    assert change(duration, before["astraea.pipeline.duration"], ("outcome", "ok")) == 1
    assert change(objects, before["astraea.pipeline.objects"], ("change", "inserted")) == 7
    assert change(alerts, before["astraea.pipeline.alerts"], ("level", "watch")) == 7


@responses.activate
def test_a_failed_pipeline_run_is_counted_with_its_reason(conn, otel_c):
    responses.get(FEED, status=503)
    before = otel_c.metric("astraea.pipeline.runs")

    code = run(["--start", "2026-11-01"], open_store=lambda settings: nullcontext(AsteroidRepository(conn)))

    assert code == ExitCode.API_UNAVAILABLE
    after = otel_c.metric("astraea.pipeline.runs")
    assert change(after, before, ("outcome", "failed"), ("reason", "api_unavailable")) == 1
    assert change(after, before, ("outcome", "ok")) == 0


@responses.activate
def test_a_dry_run_is_not_counted(otel_c):
    responses.get(FEED, json=week_feed(date(2026, 11, 1), "d"))
    before = {name: otel_c.metric(name) for name in PIPELINE_METRICS}

    assert run(["--start", "2026-11-01", "--end", "2026-11-07", "--dry-run"]) == ExitCode.OK

    assert {name: otel_c.metric(name) for name in PIPELINE_METRICS} == before


def test_a_crashed_pipeline_run_is_still_counted(conn, otel_c):
    class BrokenFeed:
        max_window_days = 7

        def fetch_records(self, start_date, end_date):
            raise KeyError("bug")

    before = otel_c.metric("astraea.pipeline.runs")
    with pytest.raises(KeyError):
        run(["--start", "2026-11-01"], open_feed=lambda settings: nullcontext(BrokenFeed()),
            open_store=lambda settings: nullcontext(AsteroidRepository(conn)))
    assert change(otel_c.metric("astraea.pipeline.runs"), before, ("outcome", "crashed")) == 1


def test_every_process_reports_as_its_own_instance():
    """Short jobs and new Cloud Run instances must not restart one shared series at zero (it hid their counts)."""
    first, second = (otel.build(TelemetryConfig(), "astraea-pipeline", span_exporter=InMemorySpanExporter(),
                                metric_reader=InMemoryMetricReader(), log_exporter=InMemoryLogRecordExporter())
                     for _ in range(2))
    ids = [p.tracer.resource.attributes["service.instance.id"] for p in (first, second)]
    assert all(ids) and ids[0] != ids[1]
    assert first.tracer.resource.attributes["service.name"] == "astraea-pipeline"
    for providers in (first, second):
        otel.shutdown(providers)


def test_logs_carry_their_trace(otel_c):
    from opentelemetry import trace

    with trace.get_tracer("test").start_as_current_span("work") as span:
        logging.getLogger("planetary_defense.test").warning("something worth a look")
    otel_c.providers.logger.force_flush()  # type: ignore[attr-defined]
    records = [r.log_record for r in otel_c.logs.get_finished_logs()
               if r.log_record.body == "something worth a look"]
    assert records and records[0].trace_id == span.get_span_context().trace_id


def test_the_api_is_traced_but_static_files_are_not(seeded, otel_c):
    app = create_app(lambda: nullcontext(seeded), today=lambda: TODAY,
                     read_limiter=RateLimiter(10_000, 1_000), write_limiter=RateLimiter(10_000, 1_000))
    otel.instrument_app(app, otel_c.providers)  # type: ignore[attr-defined]
    client = TestClient(app)
    client.get("/api/v1/summary")
    client.get("/app.js")
    server = [s for s in otel_c.spans.get_finished_spans() if s.kind.name == "SERVER"]
    routes = {(s.attributes or {}).get("http.route") for s in server}
    assert "/api/v1/summary" in routes
    assert not any("app.js" in json.dumps(dict(s.attributes or {})) for s in server)



def test_telemetry_internals_never_feed_back_into_the_log_export(otel_c):
    """OTel and urllib3 log while exporting; shipping those records again recursed and lost a batch."""
    logging.getLogger("opentelemetry.sdk.trace").warning("exporter internals")
    logging.getLogger("urllib3.connectionpool").warning("connection internals")
    logging.getLogger("planetary_defense.test").warning("application line")
    otel_c.providers.logger.force_flush()  # type: ignore[attr-defined]
    bodies = [r.log_record.body for r in otel_c.logs.get_finished_logs()]
    assert "application line" in bodies
    assert "exporter internals" not in bodies and "connection internals" not in bodies


# --------------------------------------------------------------------------- Grafana Cloud (authenticated OTLP)


def test_otlp_headers_are_parsed_url_decoded_and_kept_out_of_repr():
    assert parse_otlp_headers("") == {}
    assert parse_otlp_headers("Authorization=Basic%20abc%3D%3D, X-Scope-OrgID=astraea") == {
        "Authorization": "Basic abc==", "X-Scope-OrgID": "astraea"}
    assert parse_otlp_headers("Authorization=Basic abc==") == {"Authorization": "Basic abc=="}  # '=' in the value
    config = Settings({"TELEMETRY_ENABLED": "true", "TELEMETRY_OTLP_ENDPOINT": "https://otlp.example.net/otlp",
                       "TELEMETRY_OTLP_HEADERS": "Authorization=Basic czNjcjN0"}).telemetry()
    assert config is not None and config.headers == {"Authorization": "Basic czNjcjN0"}
    assert "czNjcjN0" not in repr(config)


@pytest.mark.parametrize("raw", ["Basic abc", "=value", "Authorization"])
def test_malformed_otlp_headers_are_config_errors(raw):
    with pytest.raises(ConfigError, match="TELEMETRY_OTLP_HEADERS"):
        parse_otlp_headers(raw)


def test_credentials_are_never_sent_over_plain_http_except_to_this_machine():
    base = {"TELEMETRY_ENABLED": "true", "TELEMETRY_OTLP_HEADERS": "Authorization=Basic czNjcjN0"}
    with pytest.raises(ConfigError, match="https://"):
        Settings({**base, "TELEMETRY_OTLP_ENDPOINT": "http://otlp.example.net/otlp"}).telemetry()
    for local in ("http://localhost:4318", "http://127.0.0.1:4318"):
        assert Settings({**base, "TELEMETRY_OTLP_ENDPOINT": local}).telemetry() is not None


class _Collector(http.server.BaseHTTPRequestHandler):
    received: list[tuple[str, str | None]] = []

    def do_POST(self) -> None:  # noqa: N802 - http.server's naming
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _Collector.received.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        pass


def test_all_three_signals_reach_the_collector_with_the_authorization_header():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Collector.received = []
    try:
        config = TelemetryConfig(f"http://127.0.0.1:{server.server_port}/otlp", "test", 60.0,
                                 {"Authorization": "Basic czNjcjN0"})
        providers = otel.build(config, "astraea-test")  # the real OTLP/HTTP exporters, not installed globally
        with providers.tracer.get_tracer("t").start_as_current_span("hello"):
            providers.meter.get_meter("t").create_counter("astraea.test").add(1)
        providers.logger.get_logger("t").emit(body="hello", severity_text="INFO")
        otel.shutdown(providers)  # flushes all three
    finally:
        server.shutdown()
    assert sorted(_Collector.received) == [(f"/otlp/v1/{signal}", "Basic czNjcjN0")
                                           for signal in ("logs", "metrics", "traces")]


# --------------------------------------------------------------------------- #
# The state of the system and the process
# --------------------------------------------------------------------------- #

def test_the_system_state_is_exported_as_gauges(otel_c):
    metrics.watch_system(SystemGauges(lambda: STATE))
    try:
        assert otel_c.metric("astraea.data.last_success_timestamp") == {(): STATE.last_success_at.timestamp()}
        assert otel_c.metric("astraea.users") == {(("state", "active"),): 3, (("state", "inactive"),): 1}
        assert otel_c.metric("astraea.proposals.pending") == {(): 2}
        assert otel_c.metric("astraea.watchlist.entries") == {(): 5}
    finally:
        metrics.watch_system(None)


def test_without_a_successful_run_or_a_source_nothing_is_reported(otel_c):
    never = SystemState(last_success_at=None, active_users=1, inactive_users=0, pending_proposals=0,
                        watchlist_entries=0)
    metrics.watch_system(SystemGauges(lambda: never))
    try:
        assert otel_c.metric("astraea.data.last_success_timestamp") == {}
        assert otel_c.metric("astraea.users")[(("state", "active"),)] == 1
    finally:
        metrics.watch_system(None)
    assert otel_c.metric("astraea.users") == {}


def test_the_process_reports_its_cpu_time_and_on_linux_its_memory(otel_c):
    metrics.watch_process()
    metrics.watch_process()  # idempotent
    cpu = otel_c.metric("process.cpu.time")
    assert set(cpu) == {(("cpu.mode", "user"),), (("cpu.mode", "system"),)}
    assert cpu[(("cpu.mode", "user"),)] > 0
    memory = otel_c.metric("process.memory.usage")
    if Path("/proc/self/statm").exists():
        assert 10_000_000 < memory[()] < 4_000_000_000
    else:
        assert memory == {}


def test_the_jobs_read_the_state_through_their_own_connection(conn):
    opened = []

    class Conn:
        def __enter__(self):
            opened.append(True)
            return conn

        def __exit__(self, *exc):
            return False

    gauges = otel.watch_system(Conn)
    try:
        state = gauges.state()
    finally:
        metrics.watch_system(None)
    assert opened == [True]
    assert state == read_system_state(conn)


def _run(conn: psycopg.Connection, status: str, finished: datetime) -> None:
    conn.execute(
        "INSERT INTO ingestion_runs (started_at, finished_at, start_date, end_date, status, windows_total,"
        " windows_done, fetched, inserted, updated, unchanged, invalid, missing_dates, new_approaches,"
        " error_category) VALUES (%s, %s, %s, %s, %s, 1, 1, 0, 0, 0, 0, 0, 0, 0, %s)",
        (finished - timedelta(minutes=1), finished, date(2026, 12, 20), date(2026, 12, 22), status,
         None if status == "success" else "network"))


def test_the_system_state_comes_from_the_database_in_one_read(seeded):
    conn = seeded
    before = read_system_state(conn)
    assert before.last_success_at is None

    ok = datetime(2026, 12, 22, 7, 2, tzinfo=UTC)
    _run(conn, "success", ok)
    _run(conn, "failed", ok + timedelta(hours=4))  # a later failure doesn't make the data fresher
    conn.execute("INSERT INTO users (email) VALUES ('a@example.org'), ('b@example.org')")
    conn.execute("INSERT INTO users (email, active) VALUES ('c@example.org', false)")
    conn.execute("INSERT INTO watchlist (neo_reference_id, priority) VALUES (%s, 'low')", (NEAR,))
    conn.execute("INSERT INTO watchlist_proposals (neo_reference_id, basis_date, reason, metrics_snapshot, source,"
                 " kind) VALUES (%s, %s, 'close and fast', '{}', 'rules', 'watch')", (NEAR, TODAY))

    state = read_system_state(conn)
    assert state.last_success_at == ok
    assert state.active_users == before.active_users + 2
    assert state.inactive_users == before.inactive_users + 1
    assert state.watchlist_entries == before.watchlist_entries + 1
    assert state.pending_proposals == before.pending_proposals + 1


@responses.activate
def test_a_pipeline_run_reports_the_system_state_it_leaves_behind(monkeypatch):
    responses.get(FEED, json=week_feed(date(2026, 11, 1), "t"))
    seen: list[SystemGauges | None] = []
    monkeypatch.setattr(otel, "setup", lambda config, name: "providers")
    monkeypatch.setattr(otel, "shutdown", lambda providers: seen.append(metrics._system))
    env = {**ENV, "TELEMETRY_ENABLED": "true"}
    try:
        assert run(["--start", "2026-11-01", "--end", "2026-11-07"], env=env,
                   open_store=lambda settings: nullcontext(InMemoryStore())) == ExitCode.OK
    finally:
        metrics.watch_system(None)
    assert len(seen) == 1 and isinstance(seen[0], SystemGauges)  # in place when the final flush reads it
