CREATE TABLE job_description_cooldowns (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    retry_at TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('transport', 'incomplete', 'invalid_detail'))
);
