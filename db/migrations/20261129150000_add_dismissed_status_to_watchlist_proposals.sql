-- Watchlist Analyst on a schedule (ADR 0006): the investigation agent's skips are stored as 'dismissed'
-- proposals, so the same pass isn't analysed again; an operator can still approve or reject them.
-- 'dismissed' is a decision (by the agent), so decided_at is set, as the existing check requires.

-- migrate:up
ALTER TABLE watchlist_proposals DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_status;
ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_status CHECK (status IN ('pending', 'approved', 'rejected', 'dismissed'));

-- migrate:down
-- Dismissed rows hold no operator decision and the agent can recreate them.
DELETE FROM watchlist_proposals WHERE status = 'dismissed';
ALTER TABLE watchlist_proposals DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_status;
ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_status CHECK (status IN ('pending', 'approved', 'rejected'));
