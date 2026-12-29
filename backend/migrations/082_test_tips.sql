CREATE TABLE test_tips (
    link_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER REFERENCES accounts(user_id) ON DELETE SET NULL,
    rupees INTEGER NOT NULL CHECK (rupees BETWEEN 50 AND 10000),
    payment_id TEXT UNIQUE,
    verified_at TEXT
);
CREATE INDEX test_tips_history ON test_tips(verified_at);
CREATE INDEX test_tips_pending ON test_tips(user_id) WHERE payment_id IS NULL;
