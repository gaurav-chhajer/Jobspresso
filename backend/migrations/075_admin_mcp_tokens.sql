CREATE TABLE admin_mcp_tokens (
    user_id INTEGER PRIMARY KEY REFERENCES accounts(user_id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    session_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
