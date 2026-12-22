-- Open sign-up (ADR 0017) is capped per day as well as in total, and only accounts that signed themselves up
-- count towards the daily cap: people an admin invites on the Users page don't. signed_up_at is when an account
-- added itself at its first sign-in; NULL for invited accounts and the first admin. A nullable column, so the
-- running version keeps working while this applies (expand only).

-- migrate:up
ALTER TABLE users ADD COLUMN IF NOT EXISTS signed_up_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS ix_users_signed_up_at ON users (signed_up_at) WHERE signed_up_at IS NOT NULL;

-- migrate:down
DROP INDEX IF EXISTS ix_users_signed_up_at;
ALTER TABLE users DROP COLUMN IF EXISTS signed_up_at;
