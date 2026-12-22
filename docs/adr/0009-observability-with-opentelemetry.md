# ADR 0009: Observability with OpenTelemetry, viewed in a local Grafana

* Status: Accepted
* Date: 2026-12-02
* Contract change: none (no API change). New optional dependency extra `telemetry`, new settings
  `TELEMETRY_*`, and an optional `lgtm` service in `docker-compose.yml`.

## Context

The app has logs on stdout and nothing else: no way to see request latency, which queries a request ran, how often
the Watchlist Analyst falls back to the rules, or how Groq behaves (latency, rate limits, tokens). Questions like
"why did the agent fall back in the scheduled run?" can only be answered by reading log text.

## Decision

* **OpenTelemetry for all three signals**, exported over **OTLP/HTTP**: traces, metrics and logs. The code uses the
  vendor-neutral `opentelemetry-api` (a no-op until configured); the SDK, exporter and instrumentations are the
  optional `telemetry` extra.
* **Off unless asked for:** `TELEMETRY_ENABLED=true` turns it on (`TELEMETRY_OTLP_ENDPOINT`, default
  `http://localhost:4318`). The Cloud Run deployment doesn't enable it; tests and CI run without it.
* **Locally, one container:** `grafana/otel-lgtm` (open source: OpenTelemetry Collector, Prometheus, Loki, Tempo,
  Grafana) as the `observability` profile of `docker-compose.yml`, with a provisioned **ASTRAEA** dashboard. No
  account; data stays on the machine.
* **What is recorded:**
  * Traces: FastAPI requests (static files excluded), every psycopg query (SQL text, never parameters), every
    outgoing `requests` call (NASA, Groq), plus our spans for an analysis run, each agent turn and tool call.
  * Logs: the Python log records, carrying their trace and span IDs (Grafana links a log line to its trace).
  * Metrics: HTTP server and client metrics from the instrumentations, plus ours (`astraea.*`): analysis runs (by
    who decided, fallback), proposals written (by kind, status, source), analysis duration, agent turns, LLM
    requests (by provider and outcome), LLM latency and tokens, proposal decisions, sign-ins (by outcome).
* **Nothing secret in telemetry:** NASA sends its key as an `api_key` query parameter, which the instrumentation's
  built-in redaction does not cover, so a request hook rewrites the URL attributes; a test asserts a key never
  appears in any span. Passwords, cookies and the Groq key (a header) are never recorded; headers aren't captured.
* **Short-lived jobs flush:** `neo-analyst` and the API shut the providers down on exit, so nothing is lost.

## Update (21/12/2026)

* **The pipeline is measured too:** `neo-pipeline` reports as `astraea-pipeline`: runs by outcome (failures by
  the exit code's name), duration, asteroids by change, and alerts scored by level (`astraea.pipeline.*`). Dry runs
  aren't counted. Data freshness is the question these answer: no `ok` run for many hours means stale alerts.
* **One instance per process:** the resource carries a random `service.instance.id`. Before, every short job and
  every new Cloud Run instance restarted the same series at zero, which Prometheus can't tell from "no change",
  so their counts were lost.
* **Structured logs on Cloud Run:** log lines are JSON with `severity`, `message`, `logger`, `time` and the
  current `trace_id`/`span_id` (`infrastructure/log_format.py`), so Cloud Logging can filter by severity; plain text
  had none. Text stays the default elsewhere; `LOG_FORMAT` overrides.

## Update (22/12/2026)

* **Gauges for the state of the system** (`application/metrics.py`): `astraea.data.last_success_timestamp`,
  `astraea.users` (by state), `astraea.proposals.pending`, `astraea.watchlist.entries`, read in one query
  (`read_system_state`). The pipeline and the analyst report them at their final flush, the API while it has
  traffic (at most every 5 minutes; Neon bills for the time it's awake, so an idle API never wakes it).
* **A time, not an age:** jobs export once and the API rarely, and an age is right only at the moment it's read.
  Grafana computes the age as `time() - max(max_over_time(...[1d]))`, which stays correct between reports, and
  a day with no report at all shows as no data, which the alert treats as firing.
* **The API process:** `process.memory.usage` (resident memory, from `/proc`, so Linux only) and `process.cpu.time`.
  No new dependency (psutil); Cloud Run's own metrics still cover the container.

## Consequences

* With telemetry off the cost is a few no-op calls. With it on, export is batched in background threads; if the
  collector is down the app keeps working and the exporter logs warnings.
* Shipping telemetry from Cloud Run (e.g. to Grafana Cloud or Google Cloud's OTLP endpoint) is a configuration
  change later: point `TELEMETRY_OTLP_ENDPOINT` there.
