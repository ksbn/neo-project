-- Watchlist Analyst investigation agent (ADR 0005): proposals record the agent's suggested priority and
-- alert threshold, and the steps it took (trace). 'agent' joins the sources; like 'llm' it names a
-- provider and model. Additive: existing rows get null suggestions and an empty trace.

-- migrate:up
ALTER TABLE watchlist_proposals
    ADD COLUMN IF NOT EXISTS suggested_priority TEXT,
    ADD COLUMN IF NOT EXISTS suggested_alert_threshold_ld DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS trace JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE watchlist_proposals
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_source,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_llm;

ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_source CHECK (source IN ('agent', 'llm', 'rules')),
    ADD CONSTRAINT chk_watchlist_proposals_llm
        CHECK ((source IN ('agent', 'llm')) = (provider IS NOT NULL AND model IS NOT NULL)),
    ADD CONSTRAINT chk_watchlist_proposals_suggested_priority
        CHECK (suggested_priority IS NULL OR suggested_priority IN ('low', 'medium', 'high', 'critical')),
    ADD CONSTRAINT chk_watchlist_proposals_suggested_threshold
        CHECK (suggested_alert_threshold_ld IS NULL
               OR (suggested_alert_threshold_ld > 0 AND suggested_alert_threshold_ld <= 100)),
    ADD CONSTRAINT chk_watchlist_proposals_agent_suggests
        CHECK (source = 'agent' OR (suggested_priority IS NULL AND suggested_alert_threshold_ld IS NULL)),
    ADD CONSTRAINT chk_watchlist_proposals_trace CHECK (jsonb_typeof(trace) = 'array');

-- migrate:down
ALTER TABLE watchlist_proposals
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_trace,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_agent_suggests,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_suggested_threshold,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_suggested_priority,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_llm,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_source;

-- Agent proposals can't be expressed without the agent columns: they become 'llm' (provider and model kept).
UPDATE watchlist_proposals SET source = 'llm' WHERE source = 'agent';

ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_source CHECK (source IN ('llm', 'rules')),
    ADD CONSTRAINT chk_watchlist_proposals_llm CHECK ((source = 'llm') = (provider IS NOT NULL AND model IS NOT NULL));

ALTER TABLE watchlist_proposals
    DROP COLUMN IF EXISTS trace,
    DROP COLUMN IF EXISTS suggested_alert_threshold_ld,
    DROP COLUMN IF EXISTS suggested_priority;
