# ADR 0013: OAuth for the MCP endpoint

* Status: Accepted
* Date: 2026-12-12
* Amended by [ADR 0014](0014-google-sign-in-with-an-allow-list.md) (sign-in with Google; the operator and demo
  accounts are gone) and [ADR 0016](0016-agents-per-user.md) (every user approves and disconnects their own agents;
  disconnecting ends access tokens at once).
* Contract change: none to `openapi.yaml`. New public endpoints beside `/mcp` when `MCP_OAUTH=true`:
  `/.well-known/oauth-protected-resource/mcp`, `/.well-known/oauth-authorization-server`, `/register`,
  `/authorize`, `/token`, `/revoke`, and the consent page `/oauth/consent` (behind the login). New settings
  `MCP_OAUTH`, `MCP_PUBLIC_URL`; new tables `mcp_oauth_clients`, `mcp_oauth_grants`; `neo-mcp --agents` and
  `--forget-agent`.

## Context

ADR 0010 protects `/mcp` with one static bearer token. Claude Code, Cursor and VS Code accept that, but ChatGPT
and claude.ai connectors accept only OAuth (or no authentication). The MCP authorization specification makes the
MCP server an OAuth 2.1 resource server that agents discover from its 401 (RFC 9728), with registration (RFC
7591), PKCE and resource indicators (RFC 8707).

## Decision

* **ASTRAEA is its own authorization server**, through the MCP SDK's implementation of the protocol endpoints
  (discovery, Dynamic Client Registration, `/authorize`, `/token`, `/revoke`, the 401 with `resource_metadata`).
  ASTRAEA supplies the provider (`mcp_server/oauth.py`).
* **The operator approves each agent.** `/authorize` sends the browser to `/oauth/consent`, behind the existing
  login; the page names the agent, where it returns, and what it will be able to do (read only, or also act,
  following `MCP_READ_ONLY`). Only the operator account can answer: the demo account gets 403. The page can't
  be framed, and an answer from another origin is refused; the session cookie is `SameSite=Strict` as well.
* **Storage**: registered agents, one-time codes (5 minutes) and refresh tokens (30 days, rotated on every use)
  in two tables, codes and tokens only as SHA-256 hashes. Registration is open, as the protocol expects, so it
  is bounded: at most 100 agents, and a registration never approved is removed after a day.
* **Access tokens are signed, not stored** (HMAC-SHA256 with a key derived from `AUTH_SESSION_SECRET` for this
  purpose only), valid one hour, bound to this server's `/mcp` as their resource.
* **The static token keeps working**: the same provider accepts it, so local clients need no change.
* **The operator manages agents** with `neo-mcp --agents` and `neo-mcp --forget-agent ID`.

## Alternatives considered

* **An external identity provider (Google, Auth0, Stytch)**: another account and service to run, and the
  operator login already exists; the consent page is what the operator needs.
* **Stateless registration and codes**: no tables, but codes must work only once and refresh tokens must be
  revocable, which needs state. Two small tables are simpler than workarounds.
* **Storing access tokens**: would allow instant revocation, at a database read per tool call; an hour's
  lifetime with revocable refresh tokens is enough for one operator.

## Consequences

* Forgetting an agent ends its refresh tokens at once; an access token it already holds works until it expires
  (at most an hour). Changing `AUTH_SESSION_SECRET` ends all access tokens immediately.
* The SDK's revocation endpoint expects a `client_secret` field even from public clients (an empty one is
  accepted); agents rarely revoke, and the operator's `--forget-agent` covers it.
* Tested end to end with the MCP SDK's own OAuth client against the server, besides the protocol details.
