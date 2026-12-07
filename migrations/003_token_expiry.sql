-- The MCP SDK keeps an access token's expiry only in memory: `_initialize()`
-- reloads the tokens from storage on a fresh process but never restores
-- `token_expiry_time`, and `is_token_valid()` treats "no known expiry" as valid.
-- So every cron container (a new process each morning) presented the stale access
-- token, got a 401, and went straight to the full browser flow — the refresh token
-- was never used. `expires_in` alone cannot rebuild the expiry because it is a
-- duration from an issue time we did not record. This is that issue time.
--
-- Existing rows get NULL and fall back to updated_at, which is within seconds of
-- the token write on any row this agent created.

ALTER TABLE mcp_tokens
    ADD COLUMN tokens_obtained_at timestamptz;

COMMENT ON COLUMN mcp_tokens.tokens_obtained_at IS
    'When `tokens` was written. With tokens->>''expires_in'', reconstructs the '
    'access-token expiry that the MCP SDK forgets across process restarts.';
