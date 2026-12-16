# ADR 0015: A watchlist per user

* Status: Accepted
* Date: 2026-12-17
* Contract change: none to the shape of `openapi.yaml`. What the watchlist, `watched` flags, summary counts and
  proposals return now depends on who is signed in; descriptions say so. New MCP error code `ACCESS_REVOKED`.
  New columns `watchlist.user_id` and `watchlist_proposals.user_id`.

## Context

With sign-in for an allow-list (ADR 0014), several people use one deployment, but they shared one watchlist and
one set of proposals: what one person watched, approved or rejected, everyone saw and could undo.

## Decision

* **Every watchlist entry and proposal belongs to one user** (`user_id`, removed with the user). The rules that
  were "one per object" are now "one per object for each user": one entry, one proposal per pass, one pending
  proposal. Two users may watch the same object with their own settings.
* **The catalog stays shared**: objects, passes, orbits and alerts are the same for everyone. Only what a person
  chose (the watchlist, its `watched` flags and counts, proposals and decisions) is theirs.
* **Who is "the user"**: in the API, the signed-in session. For an MCP agent, the user who approved it (the
  subject of its token); the static token acts for the first admin (`AUTH_ADMIN_EMAIL`). Checked on every tool call:
  when that user is paused or removed, or the first admin hasn't signed in yet, the agent gets `ACCESS_REVOKED`.
* **Idempotency keys are per user**: the owner is part of the key's scope, so one user's retry never replays
  another's response.
* **The scheduled analyst runs once per user**, for every active user who has signed in, so each gets proposals
  that fit their own watchlist and past decisions. With N users the LLM work is N times as much, within Groq's free
  limits for a small team.
* **Without sign-in** (local development) there is one unowned list (`user_id` NULL), working as before.
  `NULLS NOT DISTINCT` (PostgreSQL 15+) lets it follow the same uniqueness rules.
* **Migration**: the existing shared watchlist and proposals go to the earliest admin on the allow-list.

## Consequences

* Each repository takes an `owner`; queries compare with `IS NOT DISTINCT FROM`, which also matches the unowned
  list. The tables stay small (a person's watchlist), so the index those comparisons can't use isn't missed.
* Removing a user removes their watchlist and proposals.
* `neo-briefing` and `neo-mcp` over stdio, run locally, read the unowned list.
* Only admins could approve agents; [ADR 0016](0016-agents-per-user.md) lets every user connect their own.
