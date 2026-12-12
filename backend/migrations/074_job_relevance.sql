CREATE TABLE relevance_tasks (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    model_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','complete','failed')),
    token TEXT NOT NULL,
    lease_until TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE relevance_results (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    input_hash TEXT NOT NULL,
    model_version TEXT NOT NULL,
    score REAL NOT NULL CHECK(score>=0 AND score<=1),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(user_id,job_id)
);
