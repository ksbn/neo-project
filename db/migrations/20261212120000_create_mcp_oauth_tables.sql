-- OAuth for the MCP endpoint (ADR 0013): the agents that registered themselves (Dynamic Client Registration), and
-- the one-time authorization codes and refresh tokens issued to them. Codes and refresh tokens are stored only as
-- SHA-256 hashes; access tokens are signed and not stored. Deleting a client removes everything issued to it.

-- migrate:up
CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
    client_id   TEXT PRIMARY KEY,
    info        JSONB NOT NULL,                         -- the registered metadata (name, redirect URIs, ...)
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mcp_oauth_grants (
    token_sha256  TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    client_id     TEXT NOT NULL REFERENCES mcp_oauth_clients (client_id) ON DELETE CASCADE,
    data          JSONB NOT NULL,                       -- scopes, PKCE challenge, redirect URI, subject, ...
    expires_at    TIMESTAMPTZ NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_mcp_oauth_grants_kind CHECK (kind IN ('code', 'refresh'))
);

CREATE INDEX IF NOT EXISTS idx_mcp_oauth_grants_client ON mcp_oauth_grants (client_id);

-- migrate:down
DROP TABLE IF EXISTS mcp_oauth_grants;
DROP TABLE IF EXISTS mcp_oauth_clients;
