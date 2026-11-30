-- Shortlist titles without reading full posting payloads from the jobs table.
CREATE INDEX jobs_active_company_title ON jobs(is_active, company_id, id, title);
