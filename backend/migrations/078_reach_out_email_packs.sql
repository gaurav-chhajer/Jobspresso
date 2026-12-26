CREATE TABLE reach_out_pack_grants (
    payment_id TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES accounts(user_id) ON DELETE SET NULL,
    tier INTEGER NOT NULL CHECK (tier IN (50, 100)),
    granted_at TEXT NOT NULL
);

CREATE TABLE reach_out_person_searches (
    company_id INTEGER PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    searched_at TEXT NOT NULL
);

CREATE TABLE reach_out_person_candidates (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES reach_out_person_searches(company_id) ON DELETE CASCADE,
    provider_person_id TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    contact_id INTEGER REFERENCES company_contacts(id) ON DELETE SET NULL,
    UNIQUE (company_id, provider_person_id)
);

CREATE TABLE reach_out_search_use (
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, company_id)
);

CREATE TABLE reach_out_reveals (
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    candidate_id INTEGER NOT NULL REFERENCES reach_out_person_candidates(id) ON DELETE CASCADE,
    charged INTEGER NOT NULL DEFAULT 1 CHECK (charged IN (0, 1)),
    PRIMARY KEY (user_id, candidate_id)
);

CREATE TABLE reach_out_provider_budget (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    remaining INTEGER NOT NULL CHECK (remaining >= 0)
);
INSERT INTO reach_out_provider_budget VALUES (1, 100);

CREATE TABLE reach_out_waitlist (
    user_id INTEGER PRIMARY KEY REFERENCES accounts(user_id) ON DELETE CASCADE,
    joined_at TEXT NOT NULL
);
