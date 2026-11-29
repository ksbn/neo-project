# ADR 0006: The Watchlist Analyst runs on a schedule; the agent's skips are stored as `dismissed`

* Status: Accepted
* Date: 2026-11-29
* Contract change: `ProposalStatus` gains `dismissed`; `approve` and `reject` accept a `dismissed`
  proposal; `AnalysisResult.skipped` is now also stored. Clients switching on `status` must accept
  `dismissed`.
* Builds on: [ADR 0004](0004-watchlist-analyst-proposals.md), [ADR 0005](0005-watchlist-analyst-investigation-agent.md)

## Context

The analyst only runs when someone presses Analyze. Running it after every scheduled pipeline run
(09:00, 13:00, 19:00) means proposals are waiting when the operator opens the dashboard. But ADR 0005
did not store the agent's skips, so every scheduled run would ask the agent about the same objects
again: wasted free-tier tokens, and possibly a different answer each time.

## Decision

* **A skip is a stored decision: status `dismissed`.** It is written like a proposal (reason = the
  agent's reason, `source = agent`, trace kept, `decided_at` set) for that object and pass. The
  existing uniqueness on (object, pass) means a dismissed pass is never analysed again; a new
  qualifying pass of the same object is a new candidate, as for any other decision.
* **The operator can overrule it.** `approve` treats `dismissed` like `pending`; `reject` turns it into
  `rejected`. There is no "back to pending": approving or rejecting covers both outcomes.
* **`neo-analyst`** runs one analysis (agent when a provider is configured, rules otherwise) and shows a
  macOS notification when something new needs a decision, naming the objects and suggested priorities,
  or saying that the rules stepped in and why. Exit codes: 0 done, 1 configuration, 4 data unreadable.
* **The daily job runs it after a successful pipeline run when `ANALYST_ENABLED=true`**, best effort
  like the briefing: a failing analysis never changes the job's exit code, and Groq being down only
  means the rules decide.

## Consequences

* One agent call per new pass, not per run: re-runs on unchanged data cost no tokens.
* The Dismissed tab shows what the agent filtered out, with its reasons and trace, so a wrong skip is
  visible and can be approved.
* The migration's rollback deletes `dismissed` rows (the agent can recreate them; they hold no operator
  decision).
