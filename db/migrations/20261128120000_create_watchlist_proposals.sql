-- Watchlist Analyst proposals (ADR 0004): objects the rules suggest watching, with a reason written by a
-- free LLM or by the rules. Analysis only ever inserts 'pending' rows; an object reaches the watchlist
-- only when an operator approves a proposal, which links the new (or existing) watchlist entry back
-- through watchlist.proposal_id. Written by infrastructure.proposal_repository.ProposalRepository.
--
-- Duplicates are impossible by construction, even for concurrent runs:
--   * one proposal per (object, pass): a pass that was proposed, approved or rejected is never
--     proposed again;
--   * at most one pending proposal per object (a newer pass refreshes it).

-- migrate:up
CREATE TABLE IF NOT EXISTS watchlist_proposals (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    neo_reference_id  TEXT NOT NULL REFERENCES asteroids (neo_reference_id) ON DELETE CASCADE,
    basis_date        DATE NOT NULL,                 -- the pass the proposal is based on
    status            TEXT NOT NULL DEFAULT 'pending',
    reason            TEXT NOT NULL,
    metrics_snapshot  JSONB NOT NULL,                -- the pass's numbers when the proposal was made
    source            TEXT NOT NULL,                 -- who wrote the reason: 'llm' or 'rules'
    provider          TEXT,                          -- for 'llm': openrouter, gemini, groq or ollama
    model             TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    decided_at        TIMESTAMPTZ,

    CONSTRAINT chk_watchlist_proposals_status CHECK (status IN ('pending', 'approved', 'rejected')),
    CONSTRAINT chk_watchlist_proposals_source CHECK (source IN ('llm', 'rules')),
    CONSTRAINT chk_watchlist_proposals_llm CHECK ((source = 'llm') = (provider IS NOT NULL AND model IS NOT NULL)),
    CONSTRAINT chk_watchlist_proposals_decided CHECK ((status = 'pending') = (decided_at IS NULL)),
    CONSTRAINT chk_watchlist_proposals_reason CHECK (char_length(reason) BETWEEN 1 AND 600),
    CONSTRAINT uq_watchlist_proposals_pass UNIQUE (neo_reference_id, basis_date)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_proposals_one_pending
    ON watchlist_proposals (neo_reference_id) WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_watchlist_proposals_status_created
    ON watchlist_proposals (status, created_at DESC);

-- An approved proposal's watchlist entry (null for entries added directly).
ALTER TABLE watchlist
    ADD COLUMN IF NOT EXISTS proposal_id UUID UNIQUE REFERENCES watchlist_proposals (id) ON DELETE SET NULL;

-- migrate:down
ALTER TABLE watchlist DROP COLUMN IF EXISTS proposal_id;
DROP TABLE IF EXISTS watchlist_proposals;
