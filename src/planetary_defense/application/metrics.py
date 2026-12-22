"""Our own telemetry (ADR 0009): named metrics and a tracer, through the vendor-neutral OpenTelemetry API.

Until :func:`infrastructure.telemetry.install` sets real providers these are no-ops (the API hands out proxies that
start recording once a provider exists), so application code can record unconditionally. Attribute values are
small closed sets (kind, status, outcome...), never IDs, names or free text, to keep metric cardinality low and
telemetry free of secrets.
"""

from __future__ import annotations

from typing import Final

from opentelemetry import metrics, trace

SCOPE: Final = "planetary_defense"

meter = metrics.get_meter(SCOPE)
tracer = trace.get_tracer(SCOPE)

ANALYSIS_RUNS = meter.create_counter(
    "astraea.analysis.runs", unit="{run}",
    description="Watchlist Analyst runs, by who decided (agent or rules) and whether the rules had to step in")
ANALYSIS_DURATION = meter.create_histogram(
    "astraea.analysis.duration", unit="s", description="Duration of a Watchlist Analyst run")
PROPOSALS_WRITTEN = meter.create_counter(
    "astraea.analysis.proposals", unit="{proposal}",
    description="Proposals an analysis wrote, by kind (watch/update), status (pending/dismissed) and source")
AGENT_TURNS = meter.create_histogram(
    "astraea.agent.turns", unit="{turn}", description="Model calls the investigation agent made in one run")
LLM_REQUESTS = meter.create_counter(
    "astraea.llm.requests", unit="{request}",
    description="Chat requests to the LLM provider, by provider and outcome (ok, rate_limited, timeout, ...)")
LLM_DURATION = meter.create_histogram(
    "astraea.llm.duration", unit="s", description="Time for one LLM chat request, retries included")
LLM_TOKENS = meter.create_counter(
    "astraea.llm.tokens", unit="{token}", description="Tokens the LLM provider reported, by type (prompt/completion)")
DECISIONS = meter.create_counter(
    "astraea.proposal.decisions", unit="{decision}",
    description="Operator decisions on proposals, by decision (approve/reject) and result")
LOGINS = meter.create_counter(
    "astraea.auth.logins", unit="{attempt}",
    description="Google sign-ins, by outcome (success, not_invited, full, full_today, inactive, cancelled, expired, "
                "failed, limited); successes also by role (account: admin or user)")
MCP_TOOL_CALLS = meter.create_counter(
    "astraea.mcp.tool_calls", unit="{call}",
    description="MCP tool calls by tool and outcome: ok or the error code (ADR 0010)")
PIPELINE_RUNS = meter.create_counter(
    "astraea.pipeline.runs", unit="{run}",
    description="neo-pipeline runs by outcome (ok, partial, failed, interrupted, crashed); failures also by reason "
                "(the exit code's name). Dry runs aren't counted")
PIPELINE_DURATION = meter.create_histogram(
    "astraea.pipeline.duration", unit="s", description="Duration of a neo-pipeline run, by outcome")
PIPELINE_OBJECTS = meter.create_counter(
    "astraea.pipeline.objects", unit="{object}",
    description="Asteroids a pipeline run handled, by change (inserted, updated, unchanged, invalid)")
ALERTS_SCORED = meter.create_counter(
    "astraea.pipeline.alerts", unit="{alert}",
    description="Alerts the anomaly rules saved during pipeline runs, by level (info, watch, warning, critical). "
                "A pass that is fetched again is scored again, so this counts scorings, not new alerts")
