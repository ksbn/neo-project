# ADR 0008: The Watchlist Analyst also proposes updates to watched objects

* Status: Accepted
* Date: 2026-12-02
* Contract change: `WatchlistProposal` gains required `kind` (new `ProposalKind`: `watch` | `update`) and
  `current` (new `WatchSettings`, or null); `ProposalTrigger` gains `inside_alert_threshold` and
  `priority_escalation`; `suggested_priority` may be set by the rules for `update` proposals;
  `POST /watchlist-proposals/{id}/approve` applies an `update` to the existing entry (`200`). Clients
  switching on `kind` or `triggers` must accept the new values.
* Builds on: [ADR 0004](0004-watchlist-analyst-proposals.md), [ADR 0005](0005-watchlist-analyst-investigation-agent.md),
  [ADR 0006](0006-scheduled-watchlist-analyst-and-dismissed-proposals.md)

## Context

The analyst skipped every object already on the watchlist. But a watched object can become more urgent: a
new prediction brings it inside the entry's alert threshold, or a pass deserves a higher priority than the
operator gave it weeks ago. Nobody noticed until they looked at the object again.

## Decision

* **A second kind of proposal: `update`.** For each watchlist entry the rules take the entry's most
  significant pass (recorded in the last 30 days, or predicted within the horizon, as for `watch`) and
  propose an update when either
  * the pass comes inside the entry's alert threshold and the priority is below `high`
    (`inside_alert_threshold`), or
  * the rules' priority for the pass is higher than the entry's (`priority_escalation`).
* **The rules' priority** (also given to the agent): `critical` inside 1 LD, or potentially hazardous inside
  5 LD; `high` inside 5 LD, or potentially hazardous inside 10 LD; `medium` potentially hazardous or at
  least 1 km across; `low` otherwise. Updates only ever **raise** a priority, never lower it.
* **The rules suggest the change** (priority, and the current threshold) even without the agent, because an
  update must say what to change. The agent, when configured, may refine it or skip it, like any candidate.
* **Approving applies the change** to the existing entry: priority and alert threshold from the request, or
  the proposal's suggestion where left out; note and tags only when given. `200` with the entry; `409` if
  the entry no longer exists. Rejecting and dismissing work as for `watch` proposals.
* **Same safety:** at most one pending proposal per object; a pass already proposed *for the same kind* is
  never proposed again (uniqueness becomes object + pass + kind), so a pass that led to watching an object
  can still lead to an update later. `current` records the entry's settings when the update was proposed.

## Consequences

* The analyst's candidates include watched objects; one run can return both kinds.
* The dashboard shows an update as a change ("medium → high"), and "Apply" instead of "Approve".
* The rules now name a priority for updates; for `watch` proposals they still don't (the agent does).
