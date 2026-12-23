# ASTRAEA

[![CI](https://github.com/ksbn/neo-project/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ksbn/neo-project/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)
![PostgreSQL 18](https://img.shields.io/badge/postgresql-18-blue.svg)

**A planetary-defence control room for near-Earth asteroids.** ASTRAEA collects NASA's open asteroid data
several times a day, flags the close and dangerous passes, shows them in a dashboard with a 3D view, and lets an
AI analyst suggest which objects to watch. The analyst only proposes: a person approves every change.
AI agents such as Claude, ChatGPT and Cursor can use all of it through an MCP server.

**Try it: [astrarea.cc](https://astrarea.cc)** (sign in with a Google account).

![The ASTRAEA dashboard: alert levels, recent close approaches, data freshness, the watchlist and the 3D viewport](docs/media/dashboard.png)



https://github.com/user-attachments/assets/2d0f9c10-b9ba-4135-9b8e-73b46d2efadb



## What it does

| | |
|---|---|
| **Collects** | Pulls close approaches from NASA's NeoWs API three times a day, validates every record and keeps the history of each pass |
| **Scores** | Rules mark each pass as info, watch, warning or critical (distance, hazard flag, speed, size) |
| **Shows** | A dashboard with live filters, an approach map, and a three.js viewport that draws each pass Earth-centred or Sun-centred |
| **Investigates** | The Watchlist Analyst, an LLM agent with read-only tools, studies each candidate and proposes it, with its reasons and evidence, or skips it |
| **Asks you** | Nothing reaches your watchlist until you approve it. If the model fails, the rules take over, and the answer says so |
| **Talks to agents** | An MCP server with 10 tools, so you can ask your own AI assistant "what's close this month?" or "go through the proposals with me" |

![The 3D viewport: asteroid (2019 XF2) passing Earth at 3.09 lunar distances, with Earth, the Moon and the sunlight as they were on the pass date, and its orbital telemetry](docs/media/viewport.png)

## How it fits together

```mermaid
flowchart LR
    NASA[("NASA NeoWs API")] -->|"close approaches, orbits"| P["Pipeline<br/>GitHub Actions, 3 times a day"]
    P --> DB[("PostgreSQL<br/>Neon")]
    P --> AN["Watchlist Analyst<br/>LLM agent, rules as fallback"]
    AN -->|"proposals"| DB
    DB --> API["FastAPI on Cloud Run<br/>dashboard · REST API · MCP"]
    API --> You(["You<br/>Google sign-in"])
    API --> Agents(["AI agents<br/>Claude, ChatGPT, Cursor"])
    API -.->|"traces, metrics, logs"| OT["OpenTelemetry → Grafana"]
```

More diagrams in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Design decisions worth a look

* **Human in the loop.** The agent can read and propose but has no tool that changes the watchlist
  ([ADR 0004](docs/adr/0004-watchlist-analyst-proposals.md), [ADR 0005](docs/adr/0005-watchlist-analyst-investigation-agent.md)).
* **Fails safe.** Any model failure (rate limit, timeout, bad answer) falls back to the rules, and the result
  records who decided and why. The daily job never fails because of the AI.
* **Contract first.** [`openapi.yaml`](openapi.yaml) was written before the code, and every API test checks its
  responses against it.
* **An MCP server built for agents.** Names instead of bare IDs, short answers by default, errors that say how to
  fix them, and honest read-only hints so clients ask before changing anything
  ([ADR 0010](docs/adr/0010-mcp-server-for-llm-agents.md)). Remote clients connect with OAuth
  ([ADR 0013](docs/adr/0013-oauth-for-the-mcp-endpoint.md)).
* **Safe to retry.** Re-running any date range changes nothing that hasn't changed, and writes accept an
  `Idempotency-Key`.
* **Observable.** Traces, metrics and logs over OpenTelemetry, with a ready-made Grafana dashboard
  ([ADR 0009](docs/adr/0009-observability-with-opentelemetry.md)).
* **Locked down.** Every dependency hash-checked, actions pinned by commit, images scanned with Trivy, secrets in
  Secret Manager ([ADR 0012](docs/adr/0012-secrets-in-secret-manager.md)), a Content-Security-Policy that allows
  scripts from the site only, and rate limits keyed on the real client address
  ([ADR 0018](docs/adr/0018-client-address-and-security-headers.md)).

## How it was built

I built ASTRAEA during an intensive Claude Code course, working with Claude Code as a pair programmer. Every
significant choice is written up as an Architecture Decision Record in [docs/adr/](docs/adr/), so you can follow
how the design grew, from a simple pipeline to a deployed, multi-user app with an AI agent and an MCP server.

## Limits

* **Not an official warning system.** The authoritative sources are NASA JPL's
  [CNEOS](https://cneos.jpl.nasa.gov/) and ESA's [NEOCC](https://neo.ssa.esa.int/). ASTRAEA builds on NeoWs, which
  is derived from their work.
* **Pass dates are days only.** NeoWs gives the day of closest approach, so times are accurate to about 12 hours.
* **The hosted version has room for 40 accounts.** Anyone with a Google account can sign up at
  [astrarea.cc](https://astrarea.cc), up to 5 new accounts a day ([ADR 0017](docs/adr/0017-open-sign-up-with-a-limit.md)).
  When it's full, run your own copy with the steps below.

## Tech stack

* **Backend:** Python 3.14, FastAPI, Pydantic, psycopg
* **Data:** PostgreSQL (Docker locally, Neon in production), [dbmate](https://github.com/amacneil/dbmate) migrations
* **Frontend:** plain ES modules with no build step, three.js for the 3D viewport
* **AI:** an LLM agent on a free provider (Groq, OpenRouter, Gemini or Ollama), optional Claude for the daily
  briefing, and an MCP server
* **Ops:** Docker, Google Cloud Run, GitHub Actions (CI, deploys, the schedule), OpenTelemetry and Grafana
* **Quality:** pytest with contract tests, ruff, pyright, pip-audit, Trivy

---

# Run it yourself

## Quick Start Guide

### 1. Clone & Configure Environment
Clone the repository and copy the example environment file:

```bash
cp .env.example .env
```

Fill out your `.env` with your PostgreSQL credentials and your free NASA API key from <https://api.nasa.gov>. `DEMO_KEY` works but is limited to a few requests per hour.

### 2. Start PostgreSQL via Docker
Ensure Docker Desktop is running, then start the database:

```bash
docker compose up -d
```

This starts PostgreSQL and runs the one-shot `migrate` service, which applies any pending migrations in `db/migrations/` (see [Database Migrations](#database-migrations)).

### 3. Set Up Virtual Environment & Dependencies

```bash
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -e ".[dev]"                # the package (editable) plus test, lint and type-check tools
```

That installs the newest versions `pyproject.toml` allows. To get exactly what CI tested and the image ships
(`uv.lock`, every file hash-checked), run `pip install uv && scripts/install_locked.sh dev` instead. After
changing a dependency in `pyproject.toml`, run `uv lock` and commit `uv.lock`; CI fails if the two disagree.

### 4. Run the Pipeline
Fetch and upsert asteroid data for today:

```bash
scripts/run_pipeline.sh
```

This applies any pending migrations first, then runs the CLI (`python -m planetary_defense.cli`). Arguments are passed through, so you can give a custom date range (any length; it is fetched in 7-day windows, NASA's limit):

```bash
scripts/run_pipeline.sh --start 2026-11-10 --end 2026-11-15
scripts/run_pipeline.sh --start 2026-11-10 --dry-run   # fetch + validate only, no database writes
```

The schema step and the data step are separate programs, and `run_pipeline.sh` is the only place that combines them:

| Piece | Job | Knows about |
|---|---|---|
| `scripts/migrate.sh apply\|check` | Bring the schema up to date, or check that it is | Docker, dbmate |
| `planetary_defense.cli` | Fetch, validate, upsert | A database connection, not migrations |
| `scripts/run_pipeline.sh` | Run the schema step, then the data step | The order of the two steps |
| `scripts/daily_pipeline.sh` | Wait for the network and Docker, then call `run_pipeline.sh` | Mac sleep/wake |

`MIGRATIONS=check scripts/run_pipeline.sh` never changes the schema and refuses to run on an outdated one. `MIGRATIONS=skip` leaves out the schema step entirely, for example for a `--dry-run` without Docker. `neo-pipeline ...` (or `python -m planetary_defense.cli ...`) runs the data step on its own, without applying migrations.

`--start`/`--end` are short forms of `--start-date`/`--end-date`. Re-running any range is safe: unchanged rows are left alone, and an older close approach never overwrites a newer one.

#### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Configuration error: missing `.env` settings, or NASA rejected the API key (HTTP 401/403). Retrying won't help |
| 2 | Invalid command-line arguments |
| 3 | NASA API unavailable or rate limited; try again later |
| 4 | Database error (from `migrate.sh`: Docker not running or PostgreSQL not healthy) |
| 5 | Partial run: some 7-day windows were saved before a later one failed; re-run the same range to finish |
| 6 | Schema step failed: a migration errored, or (`MIGRATIONS=check`) migrations are pending. From `run_pipeline.sh` / `migrate.sh` only |
| 7 | NASA rejected the request (HTTP 4xx other than 401/403/429) or answered in an unexpected format (API schema changed); retrying won't help, the code needs updating |
| 130 | Interrupted (Ctrl+C) |

### 5. The dashboard and the REST API

```bash
neo-api            # http://localhost:8010  (dashboard)  ·  /api/v1  (API)  ·  /api/docs  (contract)
```

The API is **contract first**: [`openapi.yaml`](openapi.yaml) (OpenAPI 3.1) was written, linted with
`npx @redocly/cli lint openapi.yaml` and committed before any code, and CI lints it on every push.
Later contract changes are recorded as ADRs in [`docs/adr/`](docs/adr/).

| Operation | What it does |
|---|---|
| `GET /api/v1/objects` | Filter (`q`, `hazardous`, `max_distance_ld`, `min_velocity_km_s`, `min_severity`, `watched`, `approach_from`/`approach_to`), sort, paginate (`limit`/`offset`, `total`, `next_offset`/`prev_offset`) |
| `GET /api/v1/objects/{id}` | Every attribute: latest and recorded passes, cached orbit (all `null` with `tracked: false` when not cached), next predicted pass, alerts, watchlist entry; `404` if unknown |
| `POST /api/v1/watchlist` | Watch an object: validated body, `201` / `400` / `409` / `422`, optional `Idempotency-Key` |
| `GET /api/v1/watchlist` | The watchlist, newest first ([ADR 0002](docs/adr/0002-watchlist-listing-and-watched-flag.md)) |
| `GET /api/v1/summary` | KPI aggregates ([ADR 0001](docs/adr/0001-summary-endpoint-for-dashboard-kpis.md)) |
| `GET /api/v1/objects/{id}/trajectory` | 3D geometry of the latest (`pass=latest`) or next predicted (`pass=next`) Earth pass and both orbits; cache-first, NASA on a miss, straight-line fallback ([ADR 0003](docs/adr/0003-trajectory-endpoint-for-the-3d-viewport.md)) |
| `GET /api/v1/watchlist-proposals` | The Watchlist Analyst's proposals, by `status` ([section 7](#7-watchlist-analyst-proposals-with-human-approval)) |
| `POST /api/v1/watchlist-proposals/analyze` | Run the analyst now; says who decided and whether the rules stepped in |
| `POST /api/v1/watchlist-proposals/{id}/approve` | Add the object to the watchlist (or apply an update proposal); optional `Idempotency-Key` |
| `POST /api/v1/watchlist-proposals/{id}/reject` | Reject a proposal |
| `GET /api/v1/auth/session`, `POST /api/v1/auth/logout` | Who is signed in; sign out ([ADR 0014](docs/adr/0014-google-sign-in-with-an-allow-list.md)) |
| `GET /api/v1/agents`, `DELETE /api/v1/agents/{id}` | Your connected AI agents; disconnect one ([ADR 0016](docs/adr/0016-agents-per-user.md)) |
| `GET`/`POST /api/v1/users`, `PATCH`/`DELETE /api/v1/users/{id}` | Admins only: who may sign in, their role, pause or remove them |

All of them are in [`openapi.yaml`](openapi.yaml), served with ReDoc at `/api/docs`. Outside the contract:
`/livez` and `/readyz` (health checks), `/api/v1/auth/google` and its callback (the sign-in redirects), and `/mcp` (section 10).

Every error has the same `ErrorResponse` body (`code`, `message`, `details[{field, reason}]`, `request_id`,
`timestamp`) and `X-Request-ID` header: `400` unreadable request, `404`, `409` already watched, `422` body
breaks the rules / unknown object / idempotency key reused, `429` rate limited (`Retry-After`), `500` bug,
`503` database down. Driver errors and stack traces stay in the server log under the request ID.

**Idempotent writes.** Send the same `Idempotency-Key` to retry `POST /watchlist` safely: the same key and
body replays the original `201` (`Idempotent-Replayed: true`), the same key with a different body is a `422`.
A PostgreSQL advisory lock serialises concurrent retries of one key; keys expire after 24 hours; only
successful writes are stored, so a failed request can be retried with its key.

**Contract tests** (`tests/api/`): every response in the API tests is validated against `openapi.yaml`
(`tests/contract.py`), the routes must equal the contract's operations, and parametrised cases prove the
API accepts exactly the bodies and query values the contract's JSON Schema accepts.

**The dashboard** (`src/planetary_defense/web/static/`, plain ES modules, no build step) reads only through
the API, which a test enforces. It has KPI cards from `/summary` (click a severity, a day or a figure to filter);
a **3D Space Viewport** (the Control Room's three.js scene, fed by `/trajectory`) with an Orbital Telemetry card that follows the selected row, dot or watchlist entry (`v`), and a Latest / Next predicted pass toggle; live debounced search; presets and sliders, all kept in the URL; an approach map synchronised with the table
(hover highlights both, drag across dates to filter); a detail drawer that shows unknown values as
"N/A (untracked)"; a watchlist form that shows the API's field errors and retries with the same idempotency
key; a compare tray; empty and error states with Retry; and
keyboard shortcuts (`/` `j` `k` `Enter` `w` `x` `[` `]` `1`–`6` `0` `Esc` `?`).

#### The 3D Space Viewport

The viewport has two views and a toggle inside it:

* **Earth-centred:** Earth, the 1 LD ring (the Moon's distance), scale rings, and the asteroid's path 3 days either side of its latest pass. The direction comes from the orbits of the asteroid and Earth; the closest point is drawn at NASA's miss distance, and the legend shows what the orbit model alone predicted (for 2001 KF54: 18.74 LD vs NASA's 18.84 LD). The sky is real for 12:00 UTC on the pass date ([ADR 0019](docs/adr/0019-a-realistic-sky-in-the-3d-viewport.md)): sunlight from the Sun's true direction, with city lights on the night side and the glint on the oceans; Earth tilted on its axis and turned as it was; the Moon where it was, in its real phase.
* **Sun-centred:** lit by the Sun: Earth's orbit and the asteroid's, both bodies placed on the pass date, and Mercury, Venus and Mars (and Jupiter when the asteroid goes that far) for scale. The asteroid's orbit is dimmer where it dips below the plane of Earth's orbit.

The orbit is read from the local `orbital_elements` cache; NASA's `/neo/{id}` is called only on a miss, and the result is cached. If NASA has no usable orbit or can't be reached, the viewport shows a clearly labelled straight-line pass at NASA's miss distance and speed instead. The Sun-centred view is to scale (in astronomical units), with the Earth and Sun spheres enlarged; the legend says by how much. The Earth-centred view compresses distances from Earth on a logarithmic scale, so Earth, the Moon's ring and a pass at 20 LD fit on one screen: directions are true, distances are read from the scale rings, and the legend says so. three.js 0.170.0 and the textures are served by ASTRAEA itself ([`web/static/vendor/`](src/planetary_defense/web/static/vendor/three-0.170.0/SOURCES.md), checked by SHA-256 in the tests), so the viewport needs no CDN.

After each pipeline run, the orbits of that run's asteroids are fetched into the local cache, warning and critical alerts first, up to `--warm-limit` (default 100; fresh cached orbits cost no NASA call; `--no-warm-orbits` turns this off). Each orbit comes with NASA's list of Earth approaches (1900–2200), which feeds the Upcoming Approaches panel. To cover data loaded earlier, re-run its date range once, e.g. `scripts/run_pipeline.sh --start 2026-10-20 --end 2026-11-22 --warm-limit 250` (about 1.5 minutes for 200 asteroids).

---

### 6. Daily briefing

```bash
neo-briefing --print                       # free, rule-based
neo-briefing --print --writer claude-code  # Claude, on your Claude subscription
```

After each scheduled pipeline run (when `BRIEFING_ENABLED=true` in `.env`) the app writes
`briefings/YYYY-MM-DD.md` (+ `.json`) and shows a macOS notification: a headline, an attention level
(quiet / watch / warning / critical), what deserves a look and why, the data's freshness and next steps.

1. **Facts first** (`agents/facts.py`): the day's facts are read through six read-only tools
   (`agents/tools.py`, the same services and JSON shapes as the REST API): recent alerts, the closest
   passes, predicted passes with alerts, the watchlist checked against its thresholds, and pipeline
   health. If the data can't be read, nothing else runs. The facts explain their own fields.
2. **Who writes it** (`BRIEFING_WRITER`):
   * `rules` (default, **free**): plain rules over the facts. Always available.
   * `claude-code`: one `claude -p` call on your **Claude subscription** (no API credits), with the facts
     in the prompt, **no tools**, and the briefing's JSON Schema for a validated answer. API keys are
     removed from its environment so it can never bill credits; items naming objects outside the facts
     are dropped.
   * `api`: an agent on the Claude API (Opus 5.5) that calls the read-only tools itself; billed per token.
3. **Any failure falls back to the rules** (signed out, usage limit, offline, a refusal, a malformed
   answer); the file says who wrote it and why. The daily job never fails because of the briefing.

Exit codes: 0 ok (whoever wrote it), 1 configuration, 4 the data couldn't be read.

### 7. Watchlist Analyst (proposals with human approval)

```bash
curl -X POST localhost:8010/api/v1/watchlist-proposals/analyze -H 'Content-Type: application/json' -d '{}'
curl 'localhost:8010/api/v1/watchlist-proposals?status=pending'
curl -X POST localhost:8010/api/v1/watchlist-proposals/<id>/approve -H 'Idempotency-Key: approve-<id>' \
     -H 'Content-Type: application/json' -d '{"priority": "high"}'
curl -X POST localhost:8010/api/v1/watchlist-proposals/<id>/reject
curl localhost:8010/api/v1/watchlist
```

The analyst **proposes**; only `approve` adds to the watchlist ([ADR 0004](docs/adr/0004-watchlist-analyst-proposals.md)).

In the dashboard (http://localhost:8010, press `p`): the **✦ Watchlist Analyst** panel lists proposals as
cards (Pending / Approved / Rejected) with their triggers, numbers, reason, who decided (agent or rules), the
agent's suggested priority and threshold, and **How it decided** (the agent's steps and evidence).
**✦ Analyze** runs the analysis and says when it fell back to the rules; **★ Approve…** opens a short form
(priority, threshold, note prefilled with the reason, tags) and retries safely with one Idempotency-Key;
**Reject** asks for confirmation on the card.

1. **The rules choose** (`domain/proposals.py`): a pass ≤ 5 LD, a potentially hazardous object ≤ 20 LD, a
   pass ≥ 30 km/s ≤ 20 LD, or an object ≥ 1 km ≤ 50 LD; recorded passes of the last 30 days and predicted
   passes within `horizon_days`. One proposal per object (its strongest pass); watched objects are skipped.
2. **An agent investigates and decides** (optional; [ADR 0005](docs/adr/0005-watchlist-analyst-investigation-agent.md),
   `application/analyst_agent.py`): on a free provider (Groq, OpenRouter, Gemini or a local Ollama; see
   `.env.example`, e.g. `GROQ_MODEL=openai/gpt-oss-120b`) it is briefed on each shortlisted object (size,
   orbit and MOID, predicted passes, your past approvals and rejections), can look further with read-only
   tools, and **proposes** it (reason, evidence, suggested priority and alert threshold) or **skips** it.
   The code validates every call; it can't add objects, approve or touch the watchlist. Bounded to 6 model
   turns and 40 tool calls; a typical run is one call. **Any failure falls back to the rules**, and the
   response says so (`source`, `fallback_used`, `fallback_reason`). No Claude Code, no Claude subscription.
3. **Safe to retry:** a pass already proposed (pending, approved or rejected) is never proposed again, an
   object has at most one pending proposal (a stronger new pass refreshes it), and the database enforces
   both. Approving twice returns the same entry (`200`); an `Idempotency-Key` retry replays the `201`;
   the same key with a different body is `422`. A rejected proposal can't be approved (`409`).

**Updates for watched objects** ([ADR 0008](docs/adr/0008-watchlist-update-proposals.md)): objects already on the
watchlist get *update* proposals instead, when a pass comes inside the entry's alert threshold or deserves a
higher priority than the entry has (the rules' scale: critical inside 1 LD or hazardous inside 5 LD; high
inside 5 LD or hazardous inside 10 LD; medium hazardous or large; low otherwise). Priorities are only ever
raised. The card shows the change ("low → critical"); **Apply update** changes the existing entry (an empty
note or tags keep the entry's own).

**On a schedule** ([ADR 0006](docs/adr/0006-scheduled-watchlist-analyst-and-dismissed-proposals.md)): with
`ANALYST_ENABLED=true` in `.env`, the daily job runs `neo-analyst` after each successful pipeline run and shows
a macOS notification when something needs your decision ("2 new proposals: Zoozve (high), …", or "Rules
decided: groq rate-limited"). By hand: `neo-analyst --print` (`--rules-only`, `--max-proposals N`,
`--no-notify`). Objects the agent decides aren't worth watching are kept under **Dismissed** with its reason
and trace: the same pass is never sent to the agent again (a re-run on unchanged data makes no model
calls), and you can still **Approve anyway** or **Reject**. Exit codes: 0 done, 1 configuration, 4 data
unreadable; the daily job never fails because of the analyst.

### 8. Deployment (Cloud Run + Neon + GitHub Actions)

The dashboard and API run on Google Cloud Run behind sign-in with Google, with your own domain. Who gets in is
your choice: an allow-list that admins manage on the Users page ([ADR 0014](docs/adr/0014-google-sign-in-with-an-allow-list.md)),
or open sign-up with a cap on accounts and on new accounts per day ([ADR 0017](docs/adr/0017-open-sign-up-with-a-limit.md)).
The data is in Neon, and the pipeline plus the Watchlist Analyst on a GitHub Actions schedule. Step by step,
including what to create in each console: **[docs/deploy.md](docs/deploy.md)**. The pieces: `Dockerfile`,
`scripts/deploy_cloud_run.sh` (settings in the git-ignored `deploy/cloudrun.env.yaml`),
`scripts/copy_db_to_neon.sh`, `.github/workflows/scheduled-run.yml`, and `neo-api --new-session-secret` for the sign-in.

### 9. Observability: OpenTelemetry and a local Grafana

The app sends **traces, metrics and logs** over OpenTelemetry ([ADR 0009](docs/adr/0009-observability-with-opentelemetry.md)).
Locally they go to Grafana's open-source all-in-one image (OpenTelemetry Collector, Prometheus, Loki, Tempo,
Grafana); no account needed.

```bash
pip install -e ".[telemetry]"                          # the SDK and instrumentations (already in [dev])
docker compose --profile observability up -d lgtm      # Grafana on http://localhost:3000 (admin / admin)
TELEMETRY_ENABLED=true neo-api                         # or put TELEMETRY_ENABLED=true in .env
```

Grafana opens on the provisioned **ASTRAEA** dashboard (`observability/grafana/astraea.json`):

* **API:** requests per second and by route, p95 latency per route, responses by status, 5xx errors, calls to
  NASA and the LLM provider.
* **Watchlist Analyst:** runs by who decided (agent or rules) and how often the rules stepped in, proposals by
  kind and status, operator decisions.
* **LLM provider:** requests by outcome (ok, rate-limited, timeout, ...), p95 latency, tokens, agent turns per run.
* **Data pipeline:** `neo-pipeline` runs by outcome (and why a run failed), new asteroids, and alerts scored by
  level. The scheduled job sends these only with the repository variable `TELEMETRY_ENABLED=true`.
* **System state:** how old the data is (time since the last successful pipeline run), active accounts, proposals
  waiting for a decision, watchlist entries, and the API process's memory (against Cloud Run's 512 MiB) and CPU.
  The jobs report the state they leave behind; the API reads it at most every 5 minutes, and only while it has
  traffic, so it never keeps the database awake.
* **Logs and traces:** every log line (with a link to its trace) and the recent traces: each request with its
  `db.connect`, SQL queries, NASA/Groq calls, and for an analysis the agent's turns and tool calls.

The same dashboard on the live app in Grafana Cloud, over 24 hours (23/12/2026):

![System state: data 22 minutes old, 3 active accounts, 28 proposals waiting, 13 watchlist entries, and the API's memory and CPU](docs/media/grafana-system.png)

![API traffic and latency: requests per second, no server errors, p95 latency, failed sign-ins, and requests and latency by route](docs/media/grafana-api.png)

![Watchlist Analyst and LLM provider: 9 analysis runs, the rules stepped in once, 2 proposals written, 1 operator decision, 6.57k tokens used](docs/media/grafana-analyst.png)

Our own metrics are `astraea.*` (in Prometheus: `astraea_*`). The NASA key (sent as `api_key` in URLs) is redacted
from every span, and headers, cookies and passwords are never recorded. `neo-analyst` and `neo-pipeline` report as their own services
(`astraea-analyst`, `astraea-pipeline`), and every process as its own instance, so each short run's counts survive.
On Cloud Run the log lines are JSON with a `severity` (filter and alert on errors in Cloud Logging) and the
current `trace_id`; `LOG_FORMAT=json|text` overrides that. A deployment sends its telemetry to your own Grafana
Cloud stack once you configure it ([docs/deploy.md](docs/deploy.md), section 6, which also lists four ready-made
alerts); the same dashboard imports there unchanged. Stop the local stack with
`docker compose --profile observability down` (data is kept in the `neo_lgtm_data` volume).

### 10. MCP: ASTRAEA for LLM agents (Claude, ChatGPT, Cursor, ...)

An **MCP server** lets your own chat agent use ASTRAEA ([ADR 0010](docs/adr/0010-mcp-server-for-llm-agents.md)):
"what's going on today?", "tell me about Zoozve", "anything close in the next year?", "run the analyst and go
through the proposals with me". Ten tools, designed for agents: names instead of bare IDs, short answers by default
(`response_format: "detailed"` for more), hints on what to do next, and honest read-only/destructive hints so the
client asks before changing your watchlist. Two prompts, **daily_briefing** and **review_proposals**, show up as
slash commands. A failed call returns `{"error": {code, message, fix, retryable}}` with the REST API's codes and
a plain-language fix (e.g. *Use "warning"*), and answers suggest their `next_steps` as ready-to-make read calls.

| Tool | What it does |
|---|---|
| `get_situation_report` | Start here: data freshness, totals, alert levels, closest pass, alerted passes in 30 days, pending proposals |
| `search_objects` | Find objects by name and filters (alert level, hazardous, distance, dates, watched) |
| `get_object` | Everything about one object, by name ("Zoozve") or NASA ID |
| `list_upcoming_passes` | Predicted passes, scored by the anomaly rules in advance |
| `get_watchlist`, `list_watchlist_proposals` | The watchlist and the analyst's proposals |
| `watch_object`, `run_watchlist_analyst`, `approve_proposal`, `reject_proposal` | Writes (left out with `--read-only` / `MCP_READ_ONLY=true`) |

**Locally (stdio):** the client starts `neo-mcp`, which reads `.env` like `neo-api`.

```bash
claude mcp add astraea -- /path/to/neo-project/venv/bin/neo-mcp       # Claude Code
```

Claude Desktop (`claude_desktop_config.json`), Cursor (`.cursor/mcp.json`) and VS Code take the same command:

```json
{"mcpServers": {"astraea": {"command": "/path/to/neo-project/venv/bin/neo-mcp", "args": ["--read-only"]}}}
```

**Remote (HTTP):** `neo-api` serves it at `/mcp` when `MCP_ENABLED=true`. With sign-in configured it needs a token (or OAuth):
`neo-mcp --new-token` prints the token (for the client) and `MCP_TOKEN_SHA256` (for the server). For the deployed
app see [docs/deploy.md](docs/deploy.md), step 7.

```bash
claude mcp add --transport http astraea https://YOUR-APP.run.app/mcp --header "Authorization: Bearer $TOKEN"
```

**ChatGPT and claude.ai** connect with OAuth ([ADR 0013](docs/adr/0013-oauth-for-the-mcp-endpoint.md)), with
`MCP_OAUTH=true` and `MCP_PUBLIC_URL`: add `https://YOUR-APP.run.app/mcp` as a connector, and the first time a page
of ASTRAEA asks you, signed in, to allow it: it then works with your own watchlist, and **Agents** in the top bar lists and disconnects your agents. `neo-mcp --agents` lists the connected agents and
`neo-mcp --forget-agent ID` removes one. The static token keeps working next to it.

### Two tiers of data

* **Tier 1, batch (`/feed`):** each pipeline window is validated, stored, and scored by the anomaly rules; `AlertRecorder` saves the alerts to `anomaly_alerts`. Re-running a date range replaces that range's alerts, so changed thresholds apply to it.
* **Tier 2, lazy enrichment (`/neo/{id}`):** `OrbitEnricher.lookup` reads `orbital_elements` first and asks NASA only on a miss or when the cached orbit is older than `ORBIT_CACHE_MAX_AGE_DAYS` (30). If NASA is down or rate-limited it serves the stale copy with a note; with nothing cached it raises `OrbitUnavailable`. A broken cache never blocks a fresh fetch. A cache hit takes milliseconds; NASA took about 2 s.

Thresholds and the cache age can be overridden in `.env` (see `.env.example`).

### Anomaly rules and orbital math

A rule is any function `Observation -> AnomalyAlert | None`. `anomaly_rules.py` builds the defaults from `AlertThresholds` and combines them with `all_of`, so a new rule is a new function, not a subclass:

| Rule | Default | Severity |
|---|---|---|
| `close_approach` | within 1 / 5 / 10 LD | critical / warning / watch |
| `hazardous_close_pass` | potentially hazardous and within 20 LD | warning |
| `high_velocity` | at least 30 km/s | watch |
| `large_diameter` | at least 1 km (largest estimate) | watch |
| `potentially_hazardous` | NASA's hazard flag | info |

`orbital_math.py` turns Keplerian elements into positions (J2000 ecliptic frame). For the Earth-centred view, `approach_trajectory` takes the asteroid's *direction* from its orbit and Earth's, and its *distance* at closest approach from NASA, because a two-body model is far less accurate than NASA at lunar-distance scale. It also reports what the model alone predicted (`model_miss_ld`), so the UI can say how approximate the drawn path is.

Which close approach is kept is decided in one place, `domain.latest()`. The parser keeps every approach it sees, and the repository stores the newest per asteroid, so keeping the full history later only needs a new table and a second write.

---

## 🧪 Running Tests

```bash
pip install -e ".[dev]"
ruff check .    # lint
pyright         # type-check; enforces that adapters and test fakes match application/ports.py
pytest
```

Run `pyright` with the venv activated (or `pyright --pythonpath venv/bin/python`), so it sees the installed libraries.

Tests mirror the package: `tests/domain/`, `tests/application/`, `tests/infrastructure/`, `tests/api/` (every response checked against `openapi.yaml`), `tests/agents/`, `tests/web/`, plus `tests/test_cli.py` (arguments and exit codes end to end) and `tests/test_config.py`. Shared NeoWs payload builders live in `tests/support.py`, and in-memory fakes for every port in `tests/fakes.py`.

Database tests use the PostgreSQL from `.env` but never touch your data: they build a throwaway schema from `db/migrations/`, roll back every test, and drop the schema afterwards. If PostgreSQL isn't running, they are skipped.

---

## Database Migrations

The schema lives in versioned SQL files in `db/migrations/`. dbmate records applied files in a `schema_migrations` table and only runs new ones, so schema changes reach existing databases without wiping data.

```bash
docker compose run --rm migrate status            # what's applied / pending
docker compose run --rm migrate new add_something # creates db/migrations/<timestamp>_add_something.sql
docker compose run --rm migrate up                # apply pending migrations
scripts/schema_dump.sh > db/schema.sql            # after adding one: refresh the schema snapshot, commit it too
```

| Migration | Creates |
|---|---|
| `20261118000000_create_asteroids` | `asteroids`: current state, one row per asteroid with its newest close approach |
| `20261122120000_create_close_approaches` | `close_approaches`: every recorded pass (history), seeded from `asteroids` |
| `20261122120100_create_ingestion_runs` | `ingestion_runs`: one row per pipeline run, shown on the dashboard |
| `20261122140000_create_orbital_elements` | `orbital_elements`: cached orbits from `/neo/{id}` (any NEO, no foreign key) |
| `20261122140100_create_anomaly_alerts` | `anomaly_alerts`: alerts per close approach and rule, scored at ingest |
| `20261122200000_create_orbit_approaches` | `orbit_approaches`: NASA's Earth approaches (past and predicted) for each cached orbit, replaced with the orbit; `orbital_elements.approaches_known` |
| `20261122210000_create_watchlist` | `watchlist`: the objects you follow, with priority, alert threshold, note and tags |
| `20261128120000_create_watchlist_proposals` | `watchlist_proposals`: the analyst's proposals and your decisions ([ADR 0004](docs/adr/0004-watchlist-analyst-proposals.md)) |
| `20261129120000_add_agent_fields_to_watchlist_proposals` | The `agent` source, the agent's suggested priority and alert threshold, and its steps (`trace`) ([ADR 0005](docs/adr/0005-watchlist-analyst-investigation-agent.md)) |
| `20261129150000_add_dismissed_status_to_watchlist_proposals` | The `dismissed` status for objects the agent decided against ([ADR 0006](docs/adr/0006-scheduled-watchlist-analyst-and-dismissed-proposals.md)) |
| `20261202120000_add_update_kind_to_watchlist_proposals` | *Update* proposals for objects already watched ([ADR 0008](docs/adr/0008-watchlist-update-proposals.md)) |
| `20261212120000_create_mcp_oauth_tables` | `mcp_oauth_clients`, `mcp_oauth_grants`: agents connected with OAuth ([ADR 0013](docs/adr/0013-oauth-for-the-mcp-endpoint.md)) |
| `20261215120000_create_users` | `users`: who may sign in, and their role ([ADR 0014](docs/adr/0014-google-sign-in-with-an-allow-list.md)) |
| `20261216180000_add_email_key_to_users` | `users.email_key`: one account per Gmail address, however it's written |
| `20261217120000_add_user_to_watchlist_and_proposals` | A watchlist and proposals per user ([ADR 0015](docs/adr/0015-a-watchlist-per-user.md)) |
| `20261222120000_add_signed_up_to_users` | `users.signed_up_at`: the daily cap on new accounts ([ADR 0017](docs/adr/0017-open-sign-up-with-a-limit.md)) |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#5-how-the-data-is-stored) for how they are written.

Each file has a `-- migrate:up` section and a `-- migrate:down` section. Rules:

* Never edit, rename or delete a migration that is already on `main`; add a new one. Production records only each file's version, so an edit would never reach it. CI enforces this ([scripts/check_migrations.sh](scripts/check_migrations.sh)).
* Keep the previous version working: a deploy migrates Neon *before* the new code takes traffic (ADR 0011). Add nullable columns or columns with a default, backfill, and drop or rename only in a later release (expand, then contract). CI flags `DROP COLUMN`, `DROP TABLE`, `RENAME`, `ALTER COLUMN ... TYPE`, `SET NOT NULL` and `ADD COLUMN ... NOT NULL` without a default in new files; when one is safe anyway (say, a table nothing reads yet), end its line with `-- safe: <why>`.
* Commit `db/schema.sql` with the migration (`scripts/schema_dump.sh > db/schema.sql`, which uses a throwaway PostgreSQL 18 and leaves your database alone). Reviewers see the schema the migration really produces, and CI fails if the two disagree.
* If you change a `NUMERIC` column, update the matching limit in `src/planetary_defense/infrastructure/nasa_dto.py`. A test fails if they drift apart.
* Each migration runs in one transaction, and `-- migrate:up transaction:false` isn't supported (the Neon migrator, `planetary_defense.infrastructure.migrate`, refuses it), so `CREATE INDEX CONCURRENTLY` isn't available. Plain `CREATE INDEX` is fine at this data size. Add `NOT NULL` to an existing column via a `CHECK ... NOT VALID` constraint that a later migration validates.
* Files are applied in timestamp order, and `DBMATE_STRICT` rejects a file older than one already applied. If that happens after a merge, rename your file to a new timestamp (`migrate new` gives you one).

### CI

[.github/workflows/ci.yml](.github/workflows/ci.yml) runs on every push and PR, as five parallel jobs:

* **checks**: no secret in any commit (gitleaks, which prints where but never the value); `uv.lock` matches
  `pyproject.toml`; ruff, pyright and the OpenAPI lint.
* **audit**: pip-audit looks up every locked dependency in the vulnerability databases.
* **migrations**: on a PR, first checks that no migration already on the base branch was changed and that new ones don't break the running version ([scripts/check_migrations.sh](scripts/check_migrations.sh)). Then, on a fresh PostgreSQL, it applies the base branch's migrations, then the PR's with `--strict` (fails if the PR adds a migration that sorts before one already on the base branch), compares the resulting schema with `db/schema.sql`, then rolls every migration back and applies them again, which checks that each `-- migrate:down` really undoes its `up`.
* **tests**: the suite on PostgreSQL, with a coverage floor. `TESTS_REQUIRE_DB=1` makes a missing database a failure, not hundreds of skipped tests.
* **image**: builds the Dockerfile, starts it and checks it like a deploy ([scripts/smoke_image.sh](scripts/smoke_image.sh): `/livez`, `/readyz`, the login page, `401` from the API, not root), then scans it with Trivy (fails on HIGH or CRITICAL issues that have a fix).

Everything is pinned: Python packages in `uv.lock` (the image installs the same hash-checked versions), actions by commit SHA, images by digest (in `docker-compose.yml` too, where PostgreSQL is 18, like Neon). [Dependabot](.github/dependabot.yml) opens weekly update PRs, and CI tests each one. The deploy gets only the database secrets it needs, and a weekly job ([schema-drift.yml](.github/workflows/schema-drift.yml)) checks that Neon's schema still equals `db/schema.sql`.

`/livez` (the process answers) and `/readyz` (it reaches the database) are open without a session and answer only `{"status": ...}`. Cloud Run's startup and liveness probes use `/livez`, so a suspended Neon never restarts the container.

## Licence

[MIT](LICENSE). three.js and the Earth and Moon textures in [`web/static/vendor/`](src/planetary_defense/web/static/vendor/three-0.170.0/)
are unmodified copies from the three.js project (release r170), which publishes them under its own MIT licence
(the `LICENSE` next to them; sources and checksums in `SOURCES.md`). Asteroid data
comes from [NASA's NeoWs API](https://api.nasa.gov).
