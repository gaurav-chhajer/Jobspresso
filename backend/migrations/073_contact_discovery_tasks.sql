CREATE TABLE contact_discovery_tasks (
    company_id INTEGER PRIMARY KEY REFERENCES companies(id),
    run_id TEXT NOT NULL,
    claim_token TEXT,
    lease_until TEXT
);
