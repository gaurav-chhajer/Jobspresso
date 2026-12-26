ALTER TABLE reach_out_provider_budget
    ADD COLUMN pc_checked INTEGER NOT NULL DEFAULT 0 CHECK (pc_checked IN (0, 1));

CREATE TABLE reach_out_pc_lookups (
    id TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES accounts(user_id) ON DELETE SET NULL,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    candidate_id INTEGER REFERENCES reach_out_person_candidates(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_at TEXT NOT NULL,
    deadline TEXT NOT NULL,
    claim_token TEXT,
    check_budget INTEGER NOT NULL DEFAULT 0 CHECK (check_budget IN (0, 1)),
    error_code TEXT
);

CREATE UNIQUE INDEX reach_out_pc_active_target
    ON reach_out_pc_lookups(company_id, COALESCE(candidate_id, 0))
    WHERE status IN ('queued', 'running');

CREATE UNIQUE INDEX reach_out_pc_active_user
    ON reach_out_pc_lookups(user_id)
    WHERE status IN ('queued', 'running');

CREATE INDEX reach_out_pc_lookup_status ON reach_out_pc_lookups(status, deadline, created_at);
