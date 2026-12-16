-- The people who may sign in (ADR 0014): an allow-list kept by the admins. Sign-in is with Google; ASTRAEA stores
-- only what it needs to recognise someone and decide what they may do: Google's account ID (``google_sub``, set
-- at the first sign-in), the email the admin invited, the role and whether the account is active. No names, no
-- photos, no passwords. Written by infrastructure.user_repository.UserRepository.

-- migrate:up
CREATE TABLE IF NOT EXISTS users (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email            TEXT NOT NULL,
    google_sub       TEXT UNIQUE,                    -- null until the person first signs in
    role             TEXT NOT NULL DEFAULT 'user',
    active           BOOLEAN NOT NULL DEFAULT TRUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_sign_in_at  TIMESTAMPTZ,

    CONSTRAINT chk_users_role CHECK (role IN ('admin', 'user')),
    CONSTRAINT chk_users_email CHECK (email = lower(email) AND char_length(email) BETWEEN 3 AND 254
                                      AND position('@' IN email) > 1)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email ON users (email);

-- migrate:down
DROP TABLE IF EXISTS users;
