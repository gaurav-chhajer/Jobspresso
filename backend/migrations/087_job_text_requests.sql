-- Short-lived posting text for a user action. Rows expire after one hour.
CREATE TABLE job_text_requests (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    requested_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','ready','failed')),
    text_json TEXT
);
