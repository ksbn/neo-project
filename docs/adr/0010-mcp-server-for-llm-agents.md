# ADR 0010: An MCP server for LLM agents

* Status: Accepted
* Date: 2026-12-05
* Contract change: none to `openapi.yaml`. New core dependency `mcp` (the official Python SDK, 2.3.x, protocol
  revision 2026-07-28), new command `neo-mcp`, new optional endpoint `/mcp` in `neo-api`, new settings `MCP_*`.

## Context

People increasingly ask their own chat agent (Claude, ChatGPT, Cursor, ...) instead of opening a dashboard. The REST
API serves the dashboard well, but an agent using it would need the contract, would page through objects to find
one by name, would see UUIDs without names, and would get no hint about what is safe to do. The Model Context
Protocol (MCP) is how these agents discover and call tools; it is "an API for agents".

## Decision

**One MCP server over the existing application services**, `planetary_defense.mcp_server`, offered two ways:

* **stdio**, `neo-mcp`: local clients (Claude Desktop, Claude Code, Cursor, VS Code) start it as a subprocess. It
  reads `.env` like `neo-api`. Nothing but protocol goes to stdout (a test runs the real subprocess).
* **Streamable HTTP at `/mcp` inside `neo-api`**, when `MCP_ENABLED=true`: for remote clients. Stateless JSON mode
  (the 2026-07-28 protocol has no sessions), so any Cloud Run instance answers and the API's request-ID and
  telemetry middleware see ordinary JSON responses.

**Designed for agents, not mirrored from the endpoints** (Anthropic, "Writing effective tools for agents"):

* **Ten tools, shaped by workflow.** `get_situation_report` answers "what's going on?" in one call (data freshness,
  totals, alert levels, the closest pass, alerted passes in the next 30 days, pending proposals) and says what to
  look at next. `get_object` takes a **name or an ID**, a number being tried as an ID first and then as part of a
  name (designations contain years); an ambiguous name returns the choices. The rest: `search_objects`,
  `list_upcoming_passes`, `get_watchlist`, `list_watchlist_proposals`; writes `watch_object`,
  `run_watchlist_analyst`, `approve_proposal`, `reject_proposal`. Not exposed: trajectories (geometry for the 3D
  view, useless to a model) and the login.
* **Token-efficient answers.** Names next to IDs everywhere; `response_format` `concise` (default) or `detailed`;
  small default pages (10, at most 50) with `next_offset` and a `hint` ("33 match: narrow with a filter rather
  than paging"); text is compact JSON with empty fields left out (the SDK would pretty-print it). What the model
  reads up front is about 10,000 characters for all ten tools (a test keeps it under 12,000).
* **Structured output too.** Every tool publishes an `outputSchema` and returns `structuredContent` (the same data,
  nulls included) for clients and programs; models normally see only the text. The output schemas are most of the
  `tools/list` bytes (about 34,000 characters) but are not put into the model's context by Claude or ChatGPT.
* **Errors that say what to do next** (`isError` results the model reads): an unknown object suggests
  `search_objects`, an already watched one explains that settings change through an update proposal, invalid
  arguments name the field and the limit. Database or driver text never reaches the model (tested).
* **Honest annotations** so clients can ask before acting: reads are `readOnlyHint`; `approve_proposal` is
  `destructiveHint` (an update overwrites how an object is watched); `run_watchlist_analyst` is `openWorldHint`
  (it may call the LLM provider). ChatGPT treats any tool without `readOnlyHint` as a write and asks first.
* **Instructions and prompts.** The server's `instructions` (self-contained in the first 512 characters, as ChatGPT
  recommends) explain LD, the alert levels, and that the watchlist is the operator's: change it only when the user
  asks. Two prompts, `daily_briefing` and `review_proposals`, appear as slash commands in most clients.

**Access.**

* HTTP needs a **bearer token** (`Authorization: Bearer ...`) when the app has an operator login: `neo-mcp
  --new-token` prints a random 256-bit token and its SHA-256; only the digest is configured (`MCP_TOKEN_SHA256`),
  compared in constant time. A private app with `MCP_ENABLED` and no digest refuses to start (fails closed). The
  token only opens `/mcp`, never the REST API or the dashboard.
* Without a login (local development) `/mcp` works without a token, and the SDK's DNS-rebinding protection limits it
  to localhost.
* `MCP_READ_ONLY=true` (or `neo-mcp --read-only`) offers only the six read tools.

## Consequences

* Claude Code, Claude Desktop (stdio, or HTTP with a header), Cursor, VS Code and programmatic clients (the OpenAI
  Responses API and Agents SDK, Anthropic's MCP connector) can use ASTRAEA now.
* **ChatGPT's own app and claude.ai's web connectors need OAuth** (or no authentication at all); a static bearer
  token is not supported there. That is a separate step: an OAuth authorization server whose consent page is the
  operator login (the SDK has the resource-server half).
* `mcp` is capped at the tested minor (`<2.4`), as OpenTelemetry is: the SDK moved FastMCP to `MCPServer` and
  changed the wire protocol within 2026.
* The tools are tested through the SDK's own clients: in-process, over HTTP inside the API (token, no token,
  read-only, the login), and over a real stdio subprocess.
* Next, as Anthropic recommends: evaluate the tools with real tasks (does an agent find the right object, read the
  freshness, avoid writes it wasn't asked for?) and refine the descriptions from the transcripts.

## Update 2026-12-05: efficiency

Measured on the local database, per tool call:

* **The backend is divided by need** (`mcp_server/backend.py`): `catalog()`, `upcoming()`, `proposals()`,
  `analyst()` and `overview()`, each opening one connection and building only what its tools use. A search no
  longer builds the Watchlist Analyst and its LLM wiring; a test pins which entry point each tool opens.
* **An ID is checked with one query.** `get_object` by ID loaded the object twice (12 queries, about 450 ms); now
  7 queries, 50-85 ms.
* **A small connection pool** (`psycopg_pool`, at most 4) for `neo-api` and `neo-mcp`: connecting dropped from
  20-270 ms to 2-4 ms per call. It keeps nothing when idle (minimum 0, closed after 60 s unused) so Neon's compute
  can still suspend, and checks each connection before use.
* **Pass times in hours.** NeoWs gives days only; `when` ("about 21 hours ago", "in about 310 days") places a pass
  at 12:00 UTC, and the instructions state the 12-hour uncertainty. The Watchlist Analyst's briefing uses the same,
  and now gives the model named fields (diameter, orbit, passes with `when`, alerts with their messages) instead of
  packed strings and positional arrays: about 2,500 tokens for 8 candidates, up from 1,600.

## Update 2026-12-05: inputs, outputs and errors

* **Errors have one shape** for every failed call, as text and `structuredContent`:
  `{"error": {code, message, field, fix, choices, retryable, retry_after_s, incident}}`. Codes follow the REST API
  (`NOT_FOUND`, `ALREADY_WATCHED`, `STORAGE_UNAVAILABLE`, ...) plus `INVALID_ARGUMENTS`, `AMBIGUOUS_OBJECT` and
  `UNKNOWN_TOOL`. One hook (`AstraeaServer.call_tool`) builds them, so tools only raise.
* **Invalid arguments in plain words.** Pydantic's text (type codes, regular expressions, a docs link) became one
  line with an example, a readable format and the closest valid choice: `"high"` for an alert level gets
  `Use "warning"` (alert levels and priorities stay separate scales; the agent is told, not guessed for).
* **Retry or not:** a busy database is `retryable` after 5 s (as the API's `Retry-After`); a bug gets an
  `incident` ID that is logged with the traceback, and nothing from the exception reaches the agent.
* **Inputs:** `sort` takes plain words (`newest_pass`, `closest`, `fastest`, `largest`, ...); `passed_within_days`
  replaces date arithmetic.
* **Outputs:** `next_steps` are calls the agent can make as is (the next page, the proposals waiting, the object
  behind an alert), and only ever read tools; cut lists carry their totals; object answers carry `data_as_of`
  (when the pipeline last succeeded, cached for a minute); a test keeps each reply within a size budget.
* **Telemetry:** `astraea.mcp.tool_calls` counts calls by tool and outcome (`ok` or the error code).
