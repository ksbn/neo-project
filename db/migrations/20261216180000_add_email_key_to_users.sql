-- Gmail ignores dots and capital letters in the part before the @, and googlemail.com is gmail.com: one inbox,
-- one Google account. Google's sign-in returns the address as the account was created, so an admin who types
-- jane.q.doe@gmail.com for an account created as janeqdoe@gmail.com must still match (ADR 0014).
-- email_key is that comparable form; it decides matches and uniqueness, while email keeps what was typed.
-- Must equal planetary_defense.domain.users.email_key.

-- migrate:up
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_key TEXT GENERATED ALWAYS AS (
    CASE WHEN split_part(email, '@', 2) IN ('gmail.com', 'googlemail.com')
         THEN replace(split_part(email, '@', 1), '.', '') || '@gmail.com'
         ELSE email END
) STORED;

CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_key ON users (email_key);
DROP INDEX IF EXISTS uq_users_email;

-- migrate:down
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email ON users (email);
DROP INDEX IF EXISTS uq_users_email_key;
ALTER TABLE users DROP COLUMN IF EXISTS email_key;
