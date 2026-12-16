# ADR 0016: Agents per user

* Status: Accepted
* Date: 2026-12-17
* Contract change: adds `GET /agents` and `DELETE /agents/{agent_id}`, the `Agent` and `AgentList` schemas and the
  Agents tag. No change to the OAuth endpoints of ADR 0013.

## Context

ADR 0013 lets ChatGPT and claude.ai connect with OAuth, approved by an admin. Since ADR 0015 every user has their
own watchlist, and an agent works on the watchlist of the user who approved it. Only admins could approve, so
nobody else could use an agent, and nobody could see or end their agents' access without the operator's terminal.

## Decision

* **Any user on the list approves agents for themselves.** The consent page needs a signed-in user, not an admin,
  and names that user ("as ada@example.org"). The agent then acts on their watchlist only (ADR 0015).
* **Your agents, on the Agents page** (`agents.html`, `GET /agents`): the agents you allowed that are still
  connected, with when and until when (each use renews the 30 days). **Disconnect** (`DELETE /agents/{agent_id}`)
  ends your connection of that agent: its codes and refresh tokens go. Nobody sees or ends another user's agents
  there.
* **Disconnecting works at once.** Access tokens stay unstored and signed, but each is honoured only while its
  user's connection of that agent stands (a live refresh token): one small lookup per call, instead of the up to
  one hour an access token used to outlive a revocation.
* **Removing a user** also removes their agents' connections; pausing them stops their agents (ADR 0015) until
  they are resumed.
* `neo-mcp --agents` shows whom each agent works for.

## Consequences

* An agent registered once (one OAuth client) can be connected by several users, each with their own tokens and
  watchlist.
* The static token (ADR 0010) is unchanged: it acts for the first admin and isn't listed on the Agents page.
