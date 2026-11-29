# ADR 0005: The Watchlist Analyst becomes an investigation agent

* Status: Accepted
* Date: 2026-11-29
* Contract change: `WatchlistProposal` gains required `suggested_priority`, `suggested_alert_threshold_ld`
  (both nullable) and `trace` (array of the new `AgentStep`); its `source` and `AnalysisResult.source`
  become the new `ProposalSource` enum, which adds `agent`; `AnalysisResult` gains required
  `agent_turns` and `skipped` (array of the new `SkippedCandidate`). Additive for readers, except that
  clients switching on `source` must accept `agent`.
* Builds on: [ADR 0004](0004-watchlist-analyst-proposals.md)

## Context

In ADR 0004 an LLM only rewrites the reason of a candidate the rules already chose. That is a text
generator, not an agent: it can't look anything up, can't decide that a candidate isn't worth it, and
can't say how the object should be watched. Operators still had to open each object, check its next
passes and orbit, and pick a priority and threshold themselves.

The constraints of ADR 0004 still hold: a human approves every watchlist change, nothing depends on Claude
Code or a paid model at runtime (free providers such as Groq's free tier), and retries never duplicate.

## Decision

* **A tool-using agent investigates the rules' shortlist.** The rules still select and rank candidates
  (they are cheap, deterministic and tested); the first `max_proposals` new or refreshable ones are
  handed to the agent, which must end with exactly one decision per candidate.
* **Briefing first, then tools, then one batch decision.** Free tiers limit tokens per minute (Groq:
  8,000 for `openai/gpt-oss-120b`) and every model turn resends the conversation. A first version that
  had the model fetch everything itself made one tool call per turn, about three turns per candidate,
  and hit the limit after six turns without deciding anything. So the code gathers the obvious facts
  into the first message (recorded in the trace as `"by": "briefing"` steps), the model calls tools only
  to dig deeper, and decides all candidates in one call. A live run on four candidates took one turn,
  2.4 s and about 2,400 tokens.

  | Tool / step | What it is |
  |---|---|
  | `past_decisions` (briefing) | the operator's latest approvals and rejections, with triggers and distances |
  | `get_object(neo_reference_id)` | size, hazard and Sentry flags, orbit class and MOID, recent passes, alerts |
  | `upcoming_passes(neo_reference_id, years)` | predicted passes from the cached JPL orbit (briefing: 10 years; up to 50) |
  | `decide(decisions[])` | per candidate `propose` (reason, evidence, priority, alert threshold) or `skip` (reason); each item is validated alone and stored in the trace as a `propose` or `skip` step |

* **The code is the guard, not the prompt.** Every tool call is validated with a strict schema: only
  shortlisted IDs, one decision per candidate, priority from the enum, threshold in (0, 100] LD, reason
  20–400 characters, at most 5 evidence items. Invalid calls get an error result the model can correct,
  and count against the budget. `propose` can only create `pending` proposals; there is no tool that
  approves, rejects or touches the watchlist. Tool results are data from our own database; NASA's
  object names are the only free text in them, and the prompt treats all of it as data.
* **Bounded:** at most 6 model turns and 40 tool calls per run, plus the client's timeouts and bounded
  retries. Candidates the agent did not decide in budget, and every candidate when the first call
  fails, get the ADR 0004 rule-based proposal; `fallback_used`/`fallback_reason` say so.
* **Explainable:** each proposal stores its `trace` (tool, arguments, a short result summary) and the
  agent's evidence is part of the reason; the dashboard shows it under "How it decided". Suggested
  priority and threshold pre-fill the approval form; the operator can change them.
* **One client format for every provider.** OpenRouter, Groq, Gemini and Ollama all serve an
  OpenAI-compatible `chat/completions` endpoint with tool calling, so `HttpLlmClient.chat` speaks only
  that (Gemini at `/v1beta/openai`, Ollama at `/v1`). The per-provider "reason only" dialects of ADR 0004
  are removed; `source = llm` remains only for proposals made before this change.
* **Skips are not stored.** A skipped candidate appears in `skipped` and will be looked at again by a
  later run. Storing "dismissed by the agent" would need a new status and a way to undo it; revisit when
  analysis runs on a schedule.

## Consequences

* On Groq's free tier, `openai/gpt-oss-120b` is recommended (Groq has retired the Llama models;
  `openai/gpt-oss-20b` and `qwen/qwen3.8-27b` also call tools). A typical run is one or two requests;
  rate limits are handled by `Retry-After` and the rule fallback.
* Proposals can now differ by run for the same data (the model decides), but never in what the agent may
  touch; tests pin the behaviour with a scripted fake model.
* Small models may make more invalid tool calls; they cost budget, then fall back to rules.
