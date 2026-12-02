-- Update proposals for watched objects (ADR 0008). A proposal is either 'watch' (start watching) or 'update'
-- (raise how a watched object is watched). An update records the entry's settings when it was proposed
-- (current_priority, current_alert_threshold_ld), and the rules may suggest its priority. Uniqueness becomes
-- object + pass + kind, so the pass that led to watching an object can still lead to an update later.

-- migrate:up
ALTER TABLE watchlist_proposals
    ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'watch',
    ADD COLUMN IF NOT EXISTS current_priority TEXT,
    ADD COLUMN IF NOT EXISTS current_alert_threshold_ld DOUBLE PRECISION;

ALTER TABLE watchlist_proposals
    DROP CONSTRAINT IF EXISTS uq_watchlist_proposals_pass,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_agent_suggests;

ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_kind CHECK (kind IN ('watch', 'update')),
    ADD CONSTRAINT chk_watchlist_proposals_current
        CHECK ((kind = 'update') = (current_priority IS NOT NULL)),
    ADD CONSTRAINT chk_watchlist_proposals_current_priority
        CHECK (current_priority IS NULL OR current_priority IN ('low', 'medium', 'high', 'critical')),
    ADD CONSTRAINT chk_watchlist_proposals_agent_suggests
        CHECK (source = 'agent' OR kind = 'update'
               OR (suggested_priority IS NULL AND suggested_alert_threshold_ld IS NULL)),
    ADD CONSTRAINT uq_watchlist_proposals_pass UNIQUE (neo_reference_id, basis_date, kind);

-- migrate:down
-- Update proposals can't be expressed without their columns: they are removed (they hold no watchlist change
-- that wasn't already applied on approval).
DELETE FROM watchlist_proposals WHERE kind = 'update';

ALTER TABLE watchlist_proposals
    DROP CONSTRAINT IF EXISTS uq_watchlist_proposals_pass,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_agent_suggests,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_current_priority,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_current,
    DROP CONSTRAINT IF EXISTS chk_watchlist_proposals_kind;

ALTER TABLE watchlist_proposals
    ADD CONSTRAINT chk_watchlist_proposals_agent_suggests
        CHECK (source = 'agent' OR (suggested_priority IS NULL AND suggested_alert_threshold_ld IS NULL)),
    ADD CONSTRAINT uq_watchlist_proposals_pass UNIQUE (neo_reference_id, basis_date);

ALTER TABLE watchlist_proposals
    DROP COLUMN IF EXISTS current_alert_threshold_ld,
    DROP COLUMN IF EXISTS current_priority,
    DROP COLUMN IF EXISTS kind;
