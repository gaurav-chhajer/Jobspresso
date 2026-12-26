CREATE TABLE reach_out_admin_topups (
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    reveals INTEGER NOT NULL CHECK (reveals BETWEEN 0 AND 100),
    searches INTEGER NOT NULL CHECK (searches BETWEEN 0 AND 100),
    granted_at TEXT NOT NULL,
    CHECK (reveals > 0 OR searches > 0),
    PRIMARY KEY (user_id, request_id)
);
