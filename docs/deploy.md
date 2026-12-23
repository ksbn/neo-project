# Deploying ASTRAEA privately (Cloud Run + Neon + GitHub Actions)

The dashboard and API run on **Google Cloud Run**, the data lives in **Neon** (hosted Postgres), and
**GitHub Actions** runs the pipeline and the Watchlist Analyst three times a day. Everything sits behind
sign-in with Google for an allow-list of people ([ADR 0014](adr/0014-google-sign-in-with-an-allow-list.md)).
Expected cost for a small team: $0, inside the free allowances (check them when you sign up; they change).

```
 browser ──HTTPS──▶ Cloud Run (neo-api, this repo's Dockerfile)  ──TLS──▶ Neon Postgres
                                                                              ▲
 GitHub Actions cron (07:00, 11:00, 17:00 UTC): migrations ▸ neo-pipeline ▸ neo-analyst ──TLS──┘
```

Secrets (database password, NASA and Groq keys, the Google client secret, the session secret) go into Neon, Cloud Run and
GitHub yourself. Never paste them into a chat, an issue or a commit.

## 1. Neon: the database

1. Sign up at <https://neon.tech> (the Free plan; no card).
2. Create a project: name `astraea`, Postgres 17, region **AWS Europe Central 1 (Frankfurt)** (close to the
   Cloud Run region below; pick another pair if you prefer).
3. Dashboard → **Connect** → turn **Connection pooling off** → copy the connection string
   (`postgresql://neondb_owner:...@ep-....eu-central-1.aws.neon.tech/neondb?sslmode=require`).
   Its parts are the `DB_HOST`, `DB_NAME`, `DB_USER` and `DB_PASSWORD` used below.
4. Copy your local data (schema, data, and the record of applied migrations) into the empty Neon database.
   Docker Desktop must be running; nothing else to install:

   ```bash
   NEON_URL='postgresql://...the string from step 3...' scripts/copy_db_to_neon.sh
   ```

   It refuses to run if the Neon database already has tables, and prints how many asteroids arrived.

## 2. Sign-in

People sign in with Google, and only those on ASTRAEA's list get in. Create the Google OAuth client as in
section 9, and a session secret:

```bash
neo-api --new-session-secret   # prints AUTH_SESSION_SECRET=...
```

Keep both for step 3. A new `AUTH_SESSION_SECRET` later signs out every open session.

## 3. Google Cloud Run: the app

1. Create a Google Cloud account and a project, e.g. `astraea-<something>` at
   <https://console.cloud.google.com>. Cloud Run needs a **billing account** (a card); a single-operator
   dashboard that scales to zero stays inside the free tier. Optional but sensible: Billing → **Budgets &
   alerts** → a $1 budget with an email alert.

   New accounts start on the **Free Trial** (90 days or $300 of credit, no automatic charges). Before it ends,
   **upgrade to a paid (pay-as-you-go) account**, or the service is stopped and later deleted (your data is in
   Neon and stays). After upgrading, usage inside the Always Free tier is still not charged.
2. Install the Google Cloud CLI: `brew install --cask google-cloud-sdk`, or, on an older macOS where Homebrew
   compiles dependencies for a long time, Google's installer
   (`google-cloud-cli-darwin-x86_64.tar.gz` or `-arm.tar.gz` from
   <https://cloud.google.com/sdk/docs/install>, then `./google-cloud-sdk/install.sh`). Then:

   ```bash
   gcloud auth login
   gcloud config set project YOUR_PROJECT_ID
   gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com
   ```

3. Fill in the settings:

   ```bash
   cp deploy/cloudrun.env.example.yaml deploy/cloudrun.env.yaml   # git-ignored
   ```

   Edit `deploy/cloudrun.env.yaml`: the Neon values from step 1, your NASA and Groq keys, and the sign-in values
   from step 2 (section 9).
4. Deploy (builds this repo's `Dockerfile` with Cloud Build, then starts the service):

   ```bash
   scripts/deploy_cloud_run.sh          # region europe-west1 (Belgium); REGION=... to change
   ```

   It prints the URL (`https://astraea-....run.app`). Open it: you get the login page. Run the same command
   after every change you want live.

It also sets a cleanup policy on the image repository (`deploy/artifact-cleanup-policy.json`): only the last two
images are kept, so storage stays inside the free allowance. If the script prints that it could not set it, set
it once by hand in the console: Artifact Registry → `cloud-run-source-deploy` → Edit → Cleanup policies.

What the script sets: at most **one instance** and none when idle (cost stays at zero; the first request
after a quiet spell takes a few seconds), 512 MiB, and `--allow-unauthenticated`. That last one only means
Google doesn't put Cloud Run's own access control in front: the app's sign-in protects everything, and the image
refuses to start without it (`AUTH_REQUIRED=true` in the `Dockerfile`).

## 4. GitHub Actions: the schedule

Repository → **Settings → Secrets and variables → Actions**:

* **Secrets:** `DB_HOST`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` (Neon, step 1), `NASA_API_KEY`, `GROQ_API_KEY`.
* **Variables:** `DEPLOYED` = `true` (turns the workflow on); optional `GROQ_MODEL`
  (default `openai/gpt-oss-120b`) and `ANALYST_HORIZON_DAYS` (default `3653`, ten years).

Then **Actions → Scheduled pipeline and Watchlist Analyst → Run workflow** once to check it. It applies new
migrations, fetches the last three days from NASA, and runs the analyst. New proposals appear in the
dashboard's Watchlist Analyst panel (there are no macOS notifications in the cloud).

Your Mac's own schedule (launchd, `scripts/daily_pipeline.sh`) keeps filling the *local* database; the two
are now separate. To stop it: `launchctl unload ~/Library/LaunchAgents/com.neo-project.daily-pipeline.plist`.

## 5. Retire the old Streamlit deployment

The Streamlit dashboard is gone from the code. Remove what the temporary deployment left behind:

1. <https://share.streamlit.io> → your app → **⋮ → Delete**.
2. The hosted database it used (if it isn't the Neon project above): delete that project in its console.
3. The `deploy/streamlit-cloud` branch: `git push origin --delete deploy/streamlit-cloud`.

## 6. Optional: telemetry to Grafana Cloud

Locally, traces, metrics and logs go to the Grafana in Docker (README, "Observability"). The deployed app and the
schedule can send theirs to your own Grafana Cloud stack instead (free tier: 10k metric series, 50 GB of logs and
50 GB of traces, kept 14 days). Nothing is sent until you switch it on.

1. Grafana Cloud → your stack → **Connections → OpenTelemetry (OTLP) → Configure**. Note the **OTLP endpoint**
   (`https://otlp-gateway-prod-<region>.grafana.net/otlp`) and the **Instance ID**, and generate a token with
   the scopes `metrics:write`, `logs:write` and `traces:write`.
2. Build the header value on your Mac (it never needs to appear anywhere else):

   ```bash
   echo -n "INSTANCE_ID:TOKEN" | base64 | tr -d '\n'
   ```

   The setting is then `Authorization=Basic <that output>`. Treat it like a password.
3. **Cloud Run:** in `deploy/cloudrun.env.yaml` set

   ```yaml
   TELEMETRY_ENABLED: "true"
   TELEMETRY_OTLP_ENDPOINT: "https://otlp-gateway-prod-<region>.grafana.net/otlp"
   TELEMETRY_OTLP_HEADERS: "Authorization=Basic <base64>"
   TELEMETRY_ENVIRONMENT: "cloud-run"
   ```

   and run `scripts/deploy_cloud_run.sh`.
4. **The schedule:** GitHub → Settings → Secrets and variables → Actions: the **secret**
   `TELEMETRY_OTLP_HEADERS` (the same value), and the **variables** `TELEMETRY_ENABLED` = `true` and
   `TELEMETRY_OTLP_ENDPOINT` (the endpoint). Its runs report as `astraea-analyst` / `github-actions`.
5. **The dashboard:** Grafana Cloud → **Dashboards → New → Import** → upload `observability/grafana/astraea.json`.
   It picks the stack's `grafanacloud-…-prom`, `-logs` and `-traces` data sources by name; the selectors at the
   top switch them if needed.
6. **Alerts:** first check the email address of the `grafana-default-email` contact point (**Alerting → Contact
   points**). Then **Alerting → Alert rules → New alert rule**, once per row below: the `grafanacloud-…-prom` data
   source, the query, the condition "is above" the threshold given, folder `ASTRAEA`, evaluation group
   `astraea-1m` (every 1 minute) or `astraea-15m` (every 15 minutes).

   | Alert | Query | Is above | Group, pending | No data |
   |---|---|---|---|---|
   | Server errors over 5% | `(sum(rate(http_server_request_duration_seconds_count{job="astraea/astraea-api",http_response_status_code=~"5.."}[10m])) / sum(rate(http_server_request_duration_seconds_count{job="astraea/astraea-api"}[10m])) > 0.05) and sum(increase(http_server_request_duration_seconds_count{job="astraea/astraea-api"}[10m])) >= 20` | 0 | 1m, 5m | Normal |
   | Slow pages (p95 over 2 s) | `histogram_quantile(0.95, sum by (le) (rate(http_server_request_duration_seconds_bucket{job="astraea/astraea-api",http_route!~".*/analyze\|/mcp.*"}[10m])))` | 2 | 1m, 10m | Normal |
   | Analyst falling back to rules | `(sum(last_over_time(astraea_analysis_runs_total{fallback="true"}[1d])) or vector(0)) / sum(last_over_time(astraea_analysis_runs_total[1d]))` | 0.5 | 15m, 0s | Normal |
   | Data older than 16 hours | `time() - max(max_over_time(astraea_data_last_success_timestamp_seconds[1d]))` | 57600 | 15m, 0s | **Alerting** |

   In the slow-pages query, `\|` is only the table's escape: type a plain `|`.
   In the fallback query, `or vector(0)` stands in for the `fallback="true"` series, which only exists after the
   first fallback: without it the query is empty while all is well, and you can't tell that from "not wired up".

   The last one is the one that matters most: the scheduled job runs three times a day, so 16 hours means at least
   two runs failed or never started (GitHub also switches schedules off after 60 days without a commit). Its "No
   data" is **Alerting** on purpose: no report from any job or the API for a day is itself the problem. That only
   works because its query has no comparison in it: a query ending in `> 57600` returns nothing while the data is
   fresh, which Grafana counts as "no data", so the alert would fire all the time. The first query keeps its
   comparisons (it needs the 20-request minimum), so it is empty when all is well: hence "above 0" and "No data"
   Normal. All but the last stay quiet without traffic.

The headers are only accepted with an `https://` endpoint (or `localhost`), so the token can't leave unencrypted.
To switch telemetry off again, set `TELEMETRY_ENABLED` back to `"false"` and redeploy (and the variable to `false`).

## 7. Optional: the MCP endpoint for agents

`neo-api` can serve the MCP server for LLM agents at `/mcp` ([ADR 0010](adr/0010-mcp-server-for-llm-agents.md)).
It has its own token, separate from the sign-in, and opens nothing else.

1. On your Mac: `neo-mcp --new-token`. It prints two lines: the `Authorization: Bearer ...` header for the agent,
   and `MCP_TOKEN_SHA256=...` for the server. The token is shown once; keep it like a password.
2. In `deploy/cloudrun.env.yaml`:

   ```yaml
   MCP_ENABLED: "true"
   MCP_TOKEN_SHA256: "<the 64-character digest>"
   MCP_READ_ONLY: "false"   # "true": agents can read but not change the watchlist
   ```

   and run `scripts/deploy_cloud_run.sh`. The app refuses to start with `MCP_ENABLED` and no digest.
3. In the agent, for example Claude Code:

   ```bash
   claude mcp add --transport http astraea https://...run.app/mcp --header "Authorization: Bearer <token>"
   ```

   Cursor and VS Code: an `mcp.json` entry with `"url"` and `"headers": {"Authorization": "Bearer <token>"}`.
4. Check: ask the agent "What's the situation in ASTRAEA?". It calls `get_situation_report`.

To revoke access, create a new token and redeploy with its digest; the old token stops working. To switch it off,
set `MCP_ENABLED` to `"false"` and redeploy.

**ChatGPT and claude.ai (OAuth, [ADR 0013](adr/0013-oauth-for-the-mcp-endpoint.md))**: these accept no fixed
token, so the app can also let agents sign in with OAuth; each user approves their own agents, signed in.

1. In `deploy/cloudrun.env.yaml`, next to the settings above (the token can stay, for Claude Code and Cursor):

   ```yaml
   MCP_OAUTH: "true"
   MCP_PUBLIC_URL: "https://astraea-....run.app"   # the service URL, without a path
   ```

   and run `scripts/deploy_cloud_run.sh`.
2. **claude.ai**: Settings → Connectors → Add custom connector → URL `https://astraea-....run.app/mcp`.
   **ChatGPT**: Settings → Apps & Connectors → Advanced → Developer mode on, then Create → the same URL, with
   OAuth as the authentication.
3. The agent opens an ASTRAEA page: sign in with your Google account and choose **Allow**. The agent then works
   with your own watchlist (each user connects their own agents; **Agents** in the top bar lists yours and
   disconnects them). The page names the agent and what it will be able to do.
4. Check: ask it "What's the situation in ASTRAEA?".

Access tokens last an hour and renew themselves for up to 30 days of non-use. `neo-mcp --agents` (with the cloud's
database values in your environment) lists the connected agents; `neo-mcp --forget-agent ID` removes one, and
it must be approved again. Changing `AUTH_SESSION_SECRET` ends every agent's access tokens at once.

## 8. Automatic deploys from GitHub (ADR 0011)

Once this is set up, merging into `main` deploys by itself after CI passes: migrations, then a new revision with
no traffic, a smoke test of that revision, and only then all traffic. A failed step leaves the running version
serving. No Google key is stored in GitHub.

**Once, in a terminal signed in to your Google project** as its Owner (`gcloud auth login`, and
`gcloud config get-value project` shows the right project):

```bash
scripts/setup_github_deploy.sh
```

It creates a sign-in for GitHub that only this repository's `main` branch can use, and a deploy account that can
only deploy Cloud Run revisions, push images to the one repository, and act as the app's account. It's safe to
run again (existing parts are skipped) and ends by printing three values.

None of the printed values is a secret. **In GitHub**, Settings → Secrets and variables → Actions → **Variables**,
add the three printed values as variables with those names, plus `CD_ENABLED` = `true`. (`GCP_REGION` defaults to
`europe-west1` and `CLOUD_RUN_SERVICE` to `astraea`.) The database secrets are the ones the scheduled job already
uses. Optional: **`PUBLIC_URL`** = your public address (e.g. `https://astrarea.cc`), and each deploy ends by checking
it the way visitors reach it (domain, certificate, mapping), not only the new revision's own URL.

**Schema drift**: every Monday, `.github/workflows/schema-drift.yml` compares Neon's schema with `db/schema.sql`
(read-only, with the same database secrets) and fails, showing the difference, if someone changed Neon by hand or a
migration stopped halfway. By hand: `scripts/schema_dump.sh --live | diff -u db/schema.sql -` with the `DB_*`
settings in the environment.

**Try it**: Actions → **Deploy** → Run workflow (branch `main`). The run's summary names the new revision.

**Roll back**: Cloud Run → the service → **Revisions** → the previous revision → **Manage traffic** → 100%. Or:
`gcloud run services update-traffic astraea --region europe-west1 --to-revisions REVISION=100` (then
`--to-latest` again once a fixed version is deployed, so later deploys move traffic).

## 9. Sign-in with Google and the list of users (ADR 0014)

Only Google accounts on ASTRAEA's list can sign in. You are the first admin; you add everyone else.

**Once: the Google OAuth client** (Google Cloud console, your project):

1. **APIs & Services → OAuth consent screen** (Google Auth Platform → Branding / Audience): app name `ASTRAEA`,
   your support email, user type **External**. Under Data access, add only the `openid` and `.../auth/userinfo.email`
   scopes. Publish the app (Audience → Publish): with only these scopes Google doesn't need to review it, and in
   "Testing" mode only the test users you list could sign in.
2. **Clients → Create client → Web application**, name `ASTRAEA`. Authorised redirect URIs:
   * `https://astraea-....run.app/api/v1/auth/google/callback` (your service's address)
   * `http://localhost:8010/api/v1/auth/google/callback` (only if you want to try sign-in locally)
3. Copy the client ID and client secret into `deploy/cloudrun.env.yaml` (never into a chat or a commit):
   ```yaml
   AUTH_GOOGLE_CLIENT_ID: "....apps.googleusercontent.com"
   AUTH_GOOGLE_CLIENT_SECRET: "..."
   AUTH_ADMIN_EMAIL: "your-google-address@example.org"
   AUTH_PUBLIC_URL: "https://astraea-....run.app"
   AUTH_SESSION_SECRET: "..."            # already there; keep it
   AUTH_ANALYSES_PER_HOUR: "3"
   ```
   Delete the old `AUTH_USERNAME`, `AUTH_PASSWORD_HASH` and `AUTH_DEMO_*` lines (the script ignores them anyway).
4. Run `scripts/deploy_cloud_run.sh` from an up-to-date `main`. The client secret goes to Secret Manager.

**Every day**: open the app, **Sign in with Google** with `AUTH_ADMIN_EMAIL`, then **Users** in the top bar. Add
someone's Google email (as a user or an admin) and send them the link; they sign in with that Google account.
Gmail addresses match with or without dots (`a.b@gmail.com` is `ab@gmail.com`), as in Gmail itself.
**Pause** ends their access at once (and **Resume** gives it back); **Remove** takes them off the list. Nobody can
pause, demote or remove the first admin or themselves.

Users who aren't admins can run the analyst `AUTH_ANALYSES_PER_HOUR` times an hour each (each run may use your
Groq quota); admins aren't limited. Each person has their own watchlist and proposals (ADR 0015); the scheduled
analyst makes proposals for every active user who has signed in.

ASTRAEA keeps per person only the email, Google's account ID, the role and the sign-in times. The log names
people by ID (`User 1f0c… signed in (user)`), never by email.

## 10. Secrets in Secret Manager (ADR 0012)

`scripts/deploy_cloud_run.sh` keeps the secret settings (database password, API keys, the Google client secret,
the session secret, the telemetry header) in Google Secret Manager, stored in Frankfurt, and Cloud Run reads them
from there. They no longer appear in the service's settings in the console. Nothing changes in how you work: edit
`deploy/cloudrun.env.yaml` and run the script (from the venv). It adds a secret version only when a value
changed, and prints one line per secret (`stored`, `new version` or `unchanged`), never the value.

Emptying a value in the file removes it from the app on the next run.

**Once, after the first run with Secret Manager**: revisions made before it still hold the old plain values, and
anyone with view access to the project can read them there. Delete the old revisions. It's safe: they serve no
traffic, and the current one is kept:

```bash
gcloud run revisions list --service astraea --region europe-west1
gcloud run revisions delete REVISION_NAME --region europe-west1   # for each one except the first (current) line
```

For extra safety, change the values that were visible there afterwards (a new Groq or NASA key, a new session
secret via `neo-api --new-session-secret`, which signs everyone out once), then run the script again.

The old `astraea-auth-password-hash` and `astraea-auth-demo-password-hash` secrets are no longer used (ADR 0014).
Once the Google sign-in works, delete them: `gcloud secrets delete astraea-auth-password-hash` (and the demo one).

## 11. Your own domain, in Belgium, and a published Google sign-in

Until now the app lives at `…run.app` in Frankfurt, and its Google sign-in is in **Testing**: everyone must also be
a test user in Google's console, because Google won't publish an app on a `run.app` address. With a domain of your
own, the app can be published and invitees only need to be on ASTRAEA's Users page. Cloud Run attaches custom
domains only in some regions (in Europe: `europe-west1`, `europe-west4`, `europe-north1`), so the service moves to
Belgium (`europe-west1`), a few milliseconds from Neon in Frankfurt. Secrets stay where they are.

**1. Buy a numeric .xyz domain** (about $1 a year, renewals too): 6 to 9 digits, e.g. `2026417.xyz`, at a registrar
that sells the ".xyz 1.111B class" at the registry price (Namecheap, Porkbun, gen.xyz...). The app will live at a
subdomain, e.g. `astraea.2026417.xyz`. Check the renewal price before paying.

**2. Prove it's yours to Google:** [Google Search Console](https://search.google.com/search-console) → Add property →
**Domain** → `2026417.xyz` → add the TXT record it shows at your registrar's DNS → Verify. Use the same Google account
as the Cloud project.

**3. Deploy in Belgium.** In `deploy/cloudrun.env.yaml` set both addresses to the new one:
```yaml
AUTH_PUBLIC_URL: "https://astraea.2026417.xyz"
MCP_PUBLIC_URL: "https://astraea.2026417.xyz"
```
then, from an up-to-date `main`, in the venv:
```bash
scripts/deploy_cloud_run.sh          # creates the service and its image repository in europe-west1
scripts/setup_github_deploy.sh       # lets automatic deploys push images there
```
and set the GitHub variable **GCP_REGION** to `europe-west1` (Settings → Secrets and variables → Actions → Variables).
The Frankfurt service keeps running meanwhile.

**4. Attach the domain:**
```bash
gcloud beta run domain-mappings create --service astraea --domain astraea.2026417.xyz --region europe-west1
```
It prints a DNS record (a `CNAME` to `ghs.googlehosted.com`): add it at your registrar. Google then issues the
certificate, usually within 15 to 60 minutes (`gcloud beta run domain-mappings describe --domain astraea.2026417.xyz
--region europe-west1` says when it's ready).

**5. Point Google sign-in at it:** Google Auth Platform → **Clients** → ASTRAEA → Authorised redirect URIs: add
`https://astraea.2026417.xyz/api/v1/auth/google/callback`. **Branding**: app home page `https://astraea.2026417.xyz/login.html`,
privacy policy `https://astraea.2026417.xyz/privacy.html`, authorised domain `2026417.xyz`. Sign in once at the new
address to check.

**6. Publish:** **Audience → Publish app**. With only the `openid` and `email` scopes Google checks the branding (a few
days), with no security review. From then on anyone you add on the Users page can sign in; the test-user list is no
longer needed. Agents connected at the old address must connect again at the new one.

To let anyone with a Google account in, without an invitation (ADR 0017), add to `deploy/cloudrun.env.yaml`
`AUTH_OPEN_SIGNUP: "true"`, `AUTH_MAX_USERS: "25"` (the most accounts in all) and, if 5 is not right,
`AUTH_MAX_SIGNUPS_PER_DAY` (the most new accounts in any 24 hours), then run
`scripts/deploy_cloud_run.sh`. Each new account gets its own scheduled analyst run, on your Groq quota.

**7. Retire Frankfurt** once the new address works: `gcloud run services delete astraea --region europe-west3`, and the
old run.app redirect URI in the Google client.

## Updating the deployment

* **Code**: merge into `main`. CI checks it, then deploys it (section 8). Without section 8, run
  `scripts/deploy_cloud_run.sh` from an up-to-date `main` after migrating (Actions → Scheduled pipeline and
  Watchlist Analyst → Run workflow; its first step applies new migrations).
* **Settings and secrets** (`deploy/cloudrun.env.yaml`): `scripts/deploy_cloud_run.sh`. It refuses to run unless
  you are on `main`, with no uncommitted or untracked files, and equal to GitHub's `main`, so what it uploads is
  exactly what CI tested.

## Checks after deploying

* `https://...run.app/livez` and `https://...run.app/readyz` → `{"status":"ok"}` (the second one reaches Neon).
* `https://...run.app/` → the login page; `https://...run.app/api/v1/summary` → `401` before signing in.
* After signing in with Google: the dashboard with your data, the video, and **Users** and **Sign out** in the
  top bar.
* Cloud Run → the service → **Logs**: `User <id> signed in (admin)` on each sign-in; nothing else noisy.

## Troubleshooting

| Symptom | Cause |
|---|---|
| The service doesn't start; logs say `AUTH_REQUIRED is true but AUTH_GOOGLE_CLIENT_ID is not set` | The Google sign-in values are missing from `deploy/cloudrun.env.yaml` (section 9), e.g. right after this change was merged. Add them and run `scripts/deploy_cloud_run.sh`. |
| Google shows `Error 400: redirect_uri_mismatch` | The client's redirect URIs must contain exactly `AUTH_PUBLIC_URL` + `/api/v1/auth/google/callback`. |
| After Google: "This Google account isn't on the ASTRAEA list" | Add that exact email on the Users page (or sign in with `AUTH_ADMIN_EMAIL`). |
| After Google: "Google sign-in didn't work" | The logs say why (`Google sign-in failed: ...`); usually a wrong client secret. |
| `Could not connect to PostgreSQL` | A wrong Neon value, or `DB_SSLMODE` isn't `require`. |
| `password authentication failed` although the password is right | `DB_HOST` is wrong (e.g. still the template's `ep-example-…`): Neon answers for any host in the region, then rejects the login. Use `PGHOST` from Connect → Parameters only. |
| Cloud Build: `…-compute@developer.gserviceaccount.com does not have storage.objects.get access` | New projects don't grant the build account access to the uploaded source. Once: `gcloud projects add-iam-policy-binding PROJECT_ID --member="serviceAccount:PROJECT_NUMBER-compute@developer.gserviceaccount.com" --role="roles/run.builder"`, then deploy again. |
| Sign-in works but you're sent back to the login page | The browser blocked the cookie: the app must be opened over `https://` (Cloud Run always is). |
| The workflow is skipped | The `DEPLOYED` variable isn't `true`. |
| `pq: SCRAM-SHA-256 error: ... iteration count: "i=1"` | dbmate was used against Neon; its Go driver can't sign in there. The workflow uses `python -m planetary_defense.infrastructure.migrate` instead (same files and `schema_migrations` table). |
| Proposals say "Rules decided: no LLM provider is configured" | `GROQ_API_KEY` is missing (Cloud Run env file for the button, GitHub secret for the schedule). |
| Grafana Cloud stays empty; the app logs `Failed to export ... 401` | The header is wrong: build it from the Instance ID (not the stack name) and a token with the three `:write` scopes. |
| `TELEMETRY_OTLP_HEADERS would be sent over plain http` | The endpoint starts with `http://`: use Grafana Cloud's `https://` endpoint. |
| The app doesn't start: `MCP_ENABLED with sign-in needs MCP_TOKEN_SHA256` | Add the digest from `neo-mcp --new-token`, or set `MCP_ENABLED` to `"false"`. |
| The agent gets `401` from `/mcp` | The header must be exactly `Authorization: Bearer <token>`, and the token must belong to the configured digest. |
