-- Imported board inventory is separate from verified, scheduled company feeds.
CREATE TABLE ats_board_catalog (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL CHECK(platform IN ('ashby','bamboohr','greenhouse','lever','recruitee','smartrecruiters','workable','workday')),
    company_name TEXT NOT NULL,
    url TEXT NOT NULL,
    reported_live INTEGER CHECK(reported_live IS NULL OR reported_live IN (0,1)),
    reported_job_count INTEGER CHECK(reported_job_count IS NULL OR reported_job_count >= 0),
    company_id INTEGER REFERENCES companies(id),
    source_sha256 TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    UNIQUE(platform,url)
);
CREATE INDEX ats_board_catalog_company ON ats_board_catalog(company_id);
CREATE INDEX ats_board_catalog_name ON ats_board_catalog(company_name,id);
