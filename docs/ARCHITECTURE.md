# Architecture

How ASTRAEA fits together, in diagrams. They render on GitHub, and in the VS Code Markdown preview with a Mermaid
extension. The reasons behind each piece are in the [ADRs](adr/).

- [1. The big picture](#1-the-big-picture)
- [2. What one pipeline run does](#2-what-one-pipeline-run-does)
- [3. Which file depends on which](#3-which-file-depends-on-which)
- [4. How code and migrations reach production](#4-how-code-and-migrations-reach-production)
- [5. How the data is stored](#5-how-the-data-is-stored)

---

## 1. The big picture

Who runs what, and where the data goes, in production.

```mermaid
flowchart LR
    subgraph GH["GitHub Actions"]
        SCH["scheduled-run.yml<br/>07:00, 11:00, 17:00 UTC"]
        CI["ci.yml → deploy.yml<br/>every push to main"]
        DRIFT["schema-drift.yml<br/>Mondays"]
    end
    NASA[("NASA NeoWs API")]
    LLM["LLM provider<br/>Groq"]
    NEON[("PostgreSQL 18<br/>Neon")]
    subgraph GCP["Google Cloud, europe-west1"]
        RUN["Cloud Run: neo-api<br/>dashboard · REST API · MCP"]
        SM["Secret Manager"]
    end
    GRAF["Grafana Cloud<br/>traces, metrics, logs"]
    People(["People<br/>Google sign-in"]) -->|"astrarea.cc"| RUN
    Agents(["AI agents<br/>OAuth"]) -->|"/mcp"| RUN
    SCH -->|"1. migrations, 2. pipeline"| NEON
    SCH -->|"fetch the last 3 days"| NASA
    SCH -->|"3. Watchlist Analyst"| LLM
    CI -->|"migrate, then a new revision"| NEON
    CI --> RUN
    DRIFT -.->|"read-only schema check"| NEON
    RUN --> NEON
    RUN -->|"orbits on a cache miss"| NASA
    RUN -->|"Analyze button"| LLM
    SM -.->|"secrets at start-up"| RUN
    RUN -.-> GRAF
    SCH -.-> GRAF
```

| Piece | Job |
|---|---|
| `scheduled-run.yml` | Three times a day: new migrations, the pipeline (`neo-pipeline`, the last three days), then the Watchlist Analyst (`neo-analyst`) for every user |
| `ci.yml` and `deploy.yml` | Every push: checks, tests, image build and scan. On `main` also: migrate Neon, deploy a revision with no traffic, smoke-test it, move traffic, smoke-test astrarea.cc ([ADR 0011](adr/0011-continuous-deployment.md)) |
| `schema-drift.yml` | Weekly: Neon's schema, read-only, must equal `db/schema.sql` |
| Cloud Run (`neo-api`) | The dashboard, the REST API ([`openapi.yaml`](../openapi.yaml)) and the MCP endpoint, behind Google sign-in ([ADR 0014](adr/0014-google-sign-in-with-an-allow-list.md), [ADR 0017](adr/0017-open-sign-up-with-a-limit.md)). At most one instance, none when idle |
| Neon | The database. Suspends when idle; `/livez` never touches it, so a sleeping database doesn't restart the app |
| Secret Manager | The database password, the session secret, the Google client secret and the API keys ([ADR 0012](adr/0012-secrets-in-secret-manager.md)) |
| Grafana Cloud | Telemetry from the app and the scheduled jobs, the ASTRAEA dashboard and the alerts ([ADR 0009](adr/0009-observability-with-opentelemetry.md)) |

**Locally** the same programs run against Docker: `docker compose up -d` starts PostgreSQL 18 and applies the
migrations, `neo-api` serves the dashboard on http://localhost:8010, and `scripts/run_pipeline.sh` fetches data
(applying migrations first). `scripts/daily_pipeline.sh` can run it from a timer on a Mac (it waits for the
network and Docker after sleep), and `docker compose --profile observability up -d lgtm` starts a local Grafana.
`neo-mcp` serves the same MCP tools over stdio for Claude Desktop, Claude Code or Cursor.

---

## 2. What one pipeline run does

```mermaid
flowchart TD
    A["Read arguments<br/>--start / --end / --dry-run"] --> B["Split dates into 7-day windows"]
    B --> C["Connect to the database first<br/>(so NASA calls aren't wasted)"]
    C --> D{"Another window?"}
    D -->|yes| E["nasa_client.py<br/>GET /feed, with retries"]
    E --> F["nasa_dto.py<br/>check each asteroid,<br/>skip bad ones"]
    F --> G["repository.py<br/>keep the newest approach per asteroid,<br/>save in 1 transaction<br/>(only new or changed rows)"]
    G --> D
    D -->|no| H["Print summary, exit 0"]
    E -.->|"NASA failed"| X["Stop: exit 3, or 1 if the key was rejected,<br/>or 7 if the request or format was rejected<br/>(5 if earlier windows were saved)"]
    G -.->|"database failed"| Y["Stop: exit 4<br/>(or 5 if earlier windows were saved)"]
```

Each window is saved in its own transaction, so a run that stops halfway keeps the finished windows. Re-running the same dates is always safe.

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Configuration error (missing `.env` settings, or NASA rejected the API key) |
| 2 | Invalid arguments |
| 3 | NASA API unavailable or rate limited |
| 4 | Database error |
| 5 | Partial run: re-run the same dates to finish |
| 6 | Schema step failed, or migrations are pending (`run_pipeline.sh` / `migrate.sh` only) |
| 7 | NASA rejected the request, or its response format changed |
| 130 | Interrupted (Ctrl+C) |

---

## 3. Which file depends on which

```mermaid
flowchart TD
    subgraph Entry["Entry points (wiring)"]
        cli["cli.py<br/>neo-pipeline"]
        api["api/app.py<br/>neo-api: REST, pages, sign-in"]
        mcp["mcp_server/<br/>neo-mcp, /mcp"]
        agents["agents/analyst.py, briefing.py<br/>neo-analyst, neo-briefing"]
    end
    subgraph Services["application/"]
        ingest["ingest_feed.py<br/>IngestService, recorders"]
        catalog["catalog_service.py, viewport.py<br/>objects, watchlist, 3D"]
        analyst["watchlist_analyst.py, analyst_agent.py<br/>rules + LLM agent"]
        enrich["enrich_orbit.py<br/>orbit cache"]
        ports["ports.py<br/>Protocols"]
        metrics["metrics.py<br/>OpenTelemetry instruments"]
    end
    subgraph Domain["domain/ (no I/O)"]
        models["models.py, catalog.py, proposals.py, users.py"]
        rules["anomaly_rules.py, orbital_math.py"]
        errors["errors.py<br/>NeoError tree"]
    end
    subgraph Adapters["infrastructure/"]
        nasa["nasa_client.py, nasa_dto.py<br/>NASA"]
        repos["repository.py, catalog_repository.py,<br/>proposal_repository.py, user_repository.py, db.py<br/>PostgreSQL"]
        llm["llm.py<br/>Groq, OpenRouter, Gemini, Ollama"]
        tele["telemetry.py<br/>OTLP export"]
    end
    config["config.py<br/>reads the environment"]
    cli & api & mcp & agents --> Services
    cli & api & mcp & agents --> config
    cli & api & mcp & agents -->|"build"| Adapters
    Services --> Domain
    ingest & catalog & analyst & enrich --> ports
    nasa & repos & llm -. "satisfy" .-> ports
    Adapters --> Domain
    repos -.->|"expect the tables in"| mig["db/migrations/*.sql"]
    nasa -.->|"copies column size limits from"| mig
```

Solid arrows are Python imports. `domain/` imports nothing else from the package, `application/` imports only the
domain, and only the entry points pick concrete adapters. Dotted arrows to `application/ports.py` mean "has the
methods the Protocol asks for": nothing inherits, and pyright checks it in CI, for the adapters and for the test
fakes in `tests/fakes.py`. Dotted arrows to migrations are kept in sync by tests: the column size limits in
`nasa_dto.py` and the columns `repository.py` writes fail a test if they drift from the schema.

Errors: each adapter turns its library's exceptions into one `NeoError` subclass (`UpstreamUnavailable`,
`UpstreamRateLimited`, `StorageError`, `ConfigError`, `LlmUnavailable`, ...). The classes only classify. Each entry
point maps them by the most specific class: `cli.CLI_OUTCOMES` to exit codes, `api/errors.py` `API_OUTCOMES` to
HTTP statuses and error codes, `mcp_server/errors.py` to an agent-readable error with a fix. A new subclass can
never crash a handler.

---

## 4. How code and migrations reach production

```mermaid
flowchart LR
    N["migrate new name<br/>a timestamped .sql"] --> PR["Pull request"]
    PR --> CI{"CI on a fresh PostgreSQL 18"}
    CI --> G["Applied files unchanged;<br/>new ones keep the running code working"]
    CI --> S["main's migrations, then the PR's<br/>with --strict; schema = db/schema.sql"]
    CI --> RB["Roll everything back,<br/>apply again"]
    CI --> T["gitleaks, ruff, pyright, pytest,<br/>image build, Trivy"]
    G & S & RB & T --> MG["Merge to main"]
    MG --> MN["deploy.yml: migrate Neon<br/>(planetary_defense.infrastructure.migrate)"]
    MN --> REV["New Cloud Run revision,<br/>no traffic, smoke-tested"]
    REV --> TR["All traffic to it,<br/>smoke-test astrarea.cc"]
```

Neon is migrated **before** the new code takes traffic, so every migration must keep the previous release working
(expand, then contract; CI flags risky statements). Locally dbmate applies the same files; on Neon a
dbmate-compatible migrator does, over libpq, with the same `schema_migrations` table. Both apply only files not yet
recorded there, oldest timestamp first, and strict mode rejects a file older than one already applied.

---

## 5. How the data is stored

The core is three tables. `asteroids` is the **current state**: one row per asteroid with its newest close
approach, which is what the dashboard lists. `close_approaches` is the **history**: every pass the pipeline has
seen. `ingestion_runs` records **what each pipeline run did**, which the dashboard shows as the data's freshness.
Around them: alerts, the orbit cache, and the per-user tables.

```mermaid
erDiagram
    ASTEROIDS ||--o{ CLOSE_APPROACHES : "has passes"
    ASTEROIDS ||--o{ ANOMALY_ALERTS : "raised for"
    ORBITAL_ELEMENTS ||--o{ ORBIT_APPROACHES : "predicts"
    USERS ||--o{ WATCHLIST : "follows"
    USERS ||--o{ WATCHLIST_PROPOSALS : "decides"
    ASTEROIDS ||--o{ WATCHLIST : "watched as"
    ASTEROIDS {
        text neo_reference_id PK
        text name
        boolean is_potentially_hazardous
        numeric estimated_diameter_max_km
        date close_approach_date "newest pass"
        numeric relative_velocity_km_s "newest pass"
        numeric miss_distance_km "newest pass"
    }
    CLOSE_APPROACHES {
        text neo_reference_id PK, FK
        date close_approach_date PK
        text orbiting_body PK
        numeric relative_velocity_km_s
        numeric miss_distance_km
    }
    ANOMALY_ALERTS {
        text neo_reference_id PK, FK
        date close_approach_date PK
        text rule PK
        smallint severity "1 info .. 4 critical"
        timestamptz raised_at "first raised"
    }
    ORBITAL_ELEMENTS {
        text neo_reference_id PK "any NEO, no FK"
        float semi_major_axis_au
        float eccentricity
        timestamptz fetched_at "cache age"
    }
    ORBIT_APPROACHES {
        text neo_reference_id FK
        date close_approach_date "past and predicted"
        float miss_distance_km
    }
    INGESTION_RUNS {
        bigint id PK
        timestamptz finished_at
        text status "success, partial, failed"
        int inserted
        text error_category "NeoError class name"
    }
    USERS {
        uuid id PK
        text email
        text role "admin or user"
        boolean active
        timestamptz signed_up_at "open sign-up"
    }
    WATCHLIST {
        uuid id PK
        uuid user_id FK
        text neo_reference_id FK
        text priority
        float alert_threshold_ld
    }
    WATCHLIST_PROPOSALS {
        uuid id PK
        uuid user_id FK
        text neo_reference_id
        text kind "watch or update"
        text status "pending, approved, rejected, dismissed"
        text source "agent, llm or rules"
        jsonb trace "the agent's steps"
    }
```

`mcp_oauth_clients` and `mcp_oauth_grants` (not drawn) hold the AI agents connected with OAuth and their tokens,
stored as SHA-256 hashes ([ADR 0013](adr/0013-oauth-for-the-mcp-endpoint.md)). The full schema is
[`db/schema.sql`](../db/schema.sql).

How one window is written (all in one transaction, `AsteroidRepository.save`):

1. `domain.models.latest()` picks the newest observation per asteroid, which is upserted into `asteroids`. The SQL `WHERE` guard also refuses to replace a newer approach, so an old backfill or an overlapping run can't move it backwards.
2. Every observation's approach is upserted into `close_approaches`, keyed by `(neo_reference_id, close_approach_date, orbiting_body)`. A new pass adds a row; a pass NASA revised updates its numbers; a re-run changes nothing.

The `close_approaches` migration seeded the table from the approaches already in `asteroids`, so history starts with what was stored before it existed.

`ingestion_runs` gets one row per run that started fetching, written by `application.ingest_feed.IngestionRunRecorder` over its own autocommit connection, so a failed or partial run is recorded even after its data transaction rolled back. Runs that stop earlier (missing settings, database down) can't be recorded; instead the dashboard colours the data's age (amber after 12 hours, red after 30), and Grafana alerts when no run has succeeded for 16 hours. Dry runs record nothing.

`anomaly_alerts` is derived data: each pipeline window replaces the alerts of the passes it fetched (`application.ingest_feed.AlertRecorder`), keeping `raised_at` for alerts that still fire. `orbital_elements` is a cache for the 3D views, filled on demand by `application.enrich_orbit.OrbitEnricher`; it has no foreign key so that asteroids seen only through the live NASA fallback can be cached too.
