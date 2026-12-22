# Architecture Decision Records

Changes to the API contract (`openapi.yaml`) that the UI needed after the first version.
The contract is changed and linted (`npx @redocly/cli lint openapi.yaml`) before any code.

| ADR | Title | Status |
|---|---|---|
| [0001](0001-summary-endpoint-for-dashboard-kpis.md) | Summary endpoint for dashboard KPIs | Accepted |
| [0002](0002-watchlist-listing-and-watched-flag.md) | Watchlist listing and a `watched` flag on objects | Accepted |
| [0003](0003-trajectory-endpoint-for-the-3d-viewport.md) | Trajectory endpoint for the 3D Space Viewport | Accepted |
| [0004](0004-watchlist-analyst-proposals.md) | Watchlist Analyst proposals and human approval | Accepted |
| [0005](0005-watchlist-analyst-investigation-agent.md) | The Watchlist Analyst becomes an investigation agent | Accepted |
| [0006](0006-scheduled-watchlist-analyst-and-dismissed-proposals.md) | The Watchlist Analyst runs on a schedule; skips are stored as `dismissed` | Accepted |
| [0007](0007-private-deployment-with-operator-login.md) | A private deployment with one operator login | Superseded by 0014 |
| [0008](0008-watchlist-update-proposals.md) | The Watchlist Analyst also proposes updates to watched objects | Accepted |
| [0009](0009-observability-with-opentelemetry.md) | Observability with OpenTelemetry, viewed in a local Grafana | Accepted |
| [0010](0010-mcp-server-for-llm-agents.md) | An MCP server for LLM agents | Accepted |
| [0011](0011-continuous-deployment.md) | Continuous deployment from GitHub Actions to Cloud Run | Accepted |
| [0012](0012-secrets-in-secret-manager.md) | The deployment's secrets in Google Secret Manager | Accepted |
| [0013](0013-oauth-for-the-mcp-endpoint.md) | OAuth for the MCP endpoint | Accepted |
| [0014](0014-google-sign-in-with-an-allow-list.md) | Sign-in with Google for an allow-list of users | Accepted |
| [0015](0015-a-watchlist-per-user.md) | A watchlist per user | Accepted |
| [0016](0016-agents-per-user.md) | Agents per user | Accepted |
| [0017](0017-open-sign-up-with-a-limit.md) | Open sign-up with a limit | Accepted |
| [0018](0018-client-address-and-security-headers.md) | The client's address and security headers | Accepted |
| [0019](0019-a-realistic-sky-in-the-3d-viewport.md) | A realistic sky in the 3D viewport | Accepted |
