CREATE TABLE company_contact_searches (
    company_id INTEGER PRIMARY KEY REFERENCES companies(id),
    run_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','complete','failed')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error_code TEXT,
    pages_read INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE company_contacts (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    email TEXT NOT NULL,
    source_url TEXT NOT NULL,
    evidence TEXT NOT NULL,
    found_at TEXT NOT NULL,
    UNIQUE(company_id,email)
);
