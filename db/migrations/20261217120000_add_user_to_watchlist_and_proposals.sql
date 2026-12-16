-- A watchlist per user (ADR 0015): every watchlist entry and proposal belongs to one user, and the rules that were
-- "one per object" become "one per object for each user". Removing a user removes their watchlist and proposals.
--
-- user_id is NULL only where nobody signs in (local development without AUTH_GOOGLE_CLIENT_ID): that single,
-- unowned list keeps working. NULLS NOT DISTINCT (PostgreSQL 15+) makes it behave like one more user.
--
-- The entries and proposals that exist when a deployment migrates (the one shared watchlist so far) go to the
-- first admin: the earliest admin on the allow-list. Without users (local development) they stay unowned.

-- migrate:up
ALTER TABLE watchlist ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users (id) ON DELETE CASCADE;
ALTER TABLE watchlist_proposals ADD COLUMN IF NOT EXISTS user_id UUID REFERENCES users (id) ON DELETE CASCADE;

UPDATE watchlist SET user_id = (SELECT id FROM users WHERE role = 'admin' ORDER BY created_at, id LIMIT 1)
WHERE user_id IS NULL;
UPDATE watchlist_proposals SET user_id = (SELECT id FROM users WHERE role = 'admin' ORDER BY created_at, id LIMIT 1)
WHERE user_id IS NULL;

ALTER TABLE watchlist DROP CONSTRAINT IF EXISTS watchlist_neo_reference_id_key;
ALTER TABLE watchlist ADD CONSTRAINT uq_watchlist_user_object UNIQUE NULLS NOT DISTINCT (user_id, neo_reference_id);

ALTER TABLE watchlist_proposals DROP CONSTRAINT IF EXISTS uq_watchlist_proposals_pass;
ALTER TABLE watchlist_proposals
    ADD CONSTRAINT uq_watchlist_proposals_pass UNIQUE NULLS NOT DISTINCT (user_id, neo_reference_id, basis_date, kind);

DROP INDEX IF EXISTS uq_watchlist_proposals_one_pending;
CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_proposals_one_pending
    ON watchlist_proposals (user_id, neo_reference_id) NULLS NOT DISTINCT WHERE status = 'pending';

DROP INDEX IF EXISTS idx_watchlist_proposals_status_created;
CREATE INDEX IF NOT EXISTS idx_watchlist_proposals_user_status_created
    ON watchlist_proposals (user_id, status, created_at DESC);

-- migrate:down
-- Back to one shared list: only the first admin's (or the unowned) entries and proposals can stay.
DELETE FROM watchlist WHERE user_id IS DISTINCT FROM
    (SELECT id FROM users WHERE role = 'admin' ORDER BY created_at, id LIMIT 1) AND user_id IS NOT NULL;
DELETE FROM watchlist_proposals WHERE user_id IS DISTINCT FROM
    (SELECT id FROM users WHERE role = 'admin' ORDER BY created_at, id LIMIT 1) AND user_id IS NOT NULL;

DROP INDEX IF EXISTS idx_watchlist_proposals_user_status_created;
CREATE INDEX IF NOT EXISTS idx_watchlist_proposals_status_created ON watchlist_proposals (status, created_at DESC);
DROP INDEX IF EXISTS uq_watchlist_proposals_one_pending;
CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_proposals_one_pending
    ON watchlist_proposals (neo_reference_id) WHERE status = 'pending';
ALTER TABLE watchlist_proposals DROP CONSTRAINT IF EXISTS uq_watchlist_proposals_pass;
ALTER TABLE watchlist_proposals ADD CONSTRAINT uq_watchlist_proposals_pass UNIQUE (neo_reference_id, basis_date, kind);
ALTER TABLE watchlist DROP CONSTRAINT IF EXISTS uq_watchlist_user_object;
ALTER TABLE watchlist ADD CONSTRAINT watchlist_neo_reference_id_key UNIQUE (neo_reference_id);

ALTER TABLE watchlist_proposals DROP COLUMN IF EXISTS user_id;
ALTER TABLE watchlist DROP COLUMN IF EXISTS user_id;
