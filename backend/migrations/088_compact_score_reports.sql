-- deterministic_json now holds a compressed report (see backend/score_reports.py).
-- report_bytes is its stored size; 0 means no compressed report is stored.
ALTER TABLE scores ADD COLUMN report_bytes INTEGER NOT NULL DEFAULT 0 CHECK(report_bytes>=0);
-- Set when a person opened a match whose report had been removed.
ALTER TABLE scores ADD COLUMN report_requested_at TEXT;
CREATE INDEX scores_report_bytes ON scores(report_bytes) WHERE report_bytes>0;
CREATE INDEX scores_report_requested ON scores(user_id,report_requested_at) WHERE report_requested_at IS NOT NULL;
