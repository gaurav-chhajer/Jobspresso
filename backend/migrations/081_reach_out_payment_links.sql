CREATE TABLE reach_out_pack_checkouts (
    link_id TEXT PRIMARY KEY NOT NULL,
    reference_id TEXT NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    tier INTEGER NOT NULL CHECK (tier IN (50, 100)),
    amount INTEGER NOT NULL CHECK (amount > 0),
    payment_id TEXT UNIQUE REFERENCES reach_out_pack_grants(payment_id)
);
