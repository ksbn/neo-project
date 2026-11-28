# ADR 0004: Watchlist Analyst proposals and human approval

* Status: Accepted
* Date: 2026-11-28
* Contract change: adds `GET /watchlist-proposals`, `POST /watchlist-proposals/analyze`,
  `POST /watchlist-proposals/{proposal_id}/approve` and `/reject`; the `WatchlistProposal`,
  `WatchlistProposalPage`, `ProposalMetrics`, `ProposalStatus`, `ProposalTrigger`, `AnalyzeRequest`,
  `AnalysisResult` and `ApprovalRequest` schemas; the `InvalidTransition` (409) response and the
  `INVALID_TRANSITION` error code; and a required, nullable `proposal_id` on `WatchlistEntry`.

## Context

Operators should not have to find objects worth watching by hand. A "Watchlist Analyst" can select
candidates from the stored passes and suggest them with a reason, but three constraints apply:

1. **A human decides.** Nothing may reach the watchlist without an explicit approval.
2. **No paid or subscription model at runtime.** The app must keep working without Claude Code or a
   Claude subscription, so reasons are written by a free LLM provider (OpenRouter, Gemini, Groq or a
   local Ollama) when one is configured, and by deterministic rules otherwise.
3. **Retries are safe.** Re-running the analysis or retrying an approval must never create duplicate
   proposals or watchlist entries, and must not answer `500`.

## Decision

* **Selection is deterministic; the LLM only writes the reason.** Rules pick candidates from recorded
  passes of the last 30 days and predicted passes within `horizon_days`: inside the warning distance
  (5 LD), potentially hazardous inside 20 LD, at least 30 km/s inside 20 LD, or at least 1 km across
  inside 50 LD (thresholds follow the alert settings). An LLM can't add, remove or reorder candidates;
  any item it names outside the candidates is ignored, and any candidate it skips gets the rule reason.
* **Analysis only writes `pending` proposals** (`watchlist_proposals`). An object has at most one
  pending proposal (a newer qualifying pass refreshes it); a pass already proposed, whether pending,
  approved or rejected, is never proposed again; watched objects are skipped. Database constraints
  enforce both, so concurrent runs can't duplicate.
* **Approval is the only path to the watchlist** and reuses the existing `watchlist` table rather than
  adding a second one: the spec's `neo_id` is `neo_reference_id` (already unique), `reason` is the
  entry's `note` (defaulting to the proposal's reason), `approved_at` is `created_at`, and a new
  nullable `proposal_id` links the entry to its proposal. Approving an approved proposal returns the
  same entry (`200`); an object already watched is linked, not duplicated (`200`); an
  `Idempotency-Key` replays the first answer and rejects reuse with a different body (`422`), using the
  existing idempotency mechanism.
* **State transitions are explicit:** `pending → approved` and `pending → rejected`; repeating a
  decision is a no-op; `rejected → approved` and `approved → rejected` are `409 INVALID_TRANSITION`.
* **Provider choice is configuration** (`LLM_PROVIDER`, or the first provider with a key / model in
  `.env`). Every response says who wrote the reasons (`source`, `provider`, `model`) and, when an LLM
  was asked for but not used, `fallback_used` and `fallback_reason`.

## Consequences

* The watchlist gets curated suggestions without giving a model any power over it.
* Free tiers rate-limit and change models often; the rules make that invisible apart from the wording
  of the reasons, and the response says which was used.
* Candidate data is public NASA data, so sending it to a third-party LLM discloses nothing private.
* `WatchlistEntry.proposal_id` is a new required (nullable) response field: additive for JSON clients
  that ignore unknown fields; a strict client generated from the previous contract must be regenerated.
