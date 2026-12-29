CREATE TABLE live_tips (
    link_id TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER REFERENCES accounts(user_id) ON DELETE SET NULL,
    rupees INTEGER NOT NULL CHECK (rupees BETWEEN 50 AND 10000),
    payment_id TEXT UNIQUE,
    verified_at TEXT
);
CREATE INDEX live_tips_history ON live_tips(verified_at);
CREATE INDEX live_tips_pending ON live_tips(user_id) WHERE payment_id IS NULL;
