CREATE TABLE relevance_catalog_revision (
    id INTEGER PRIMARY KEY CHECK(id=1),
    revision INTEGER NOT NULL
);
INSERT INTO relevance_catalog_revision VALUES (1,0);

CREATE TABLE relevance_snapshots (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    identity TEXT NOT NULL,
    revision INTEGER NOT NULL,
    summary_json TEXT NOT NULL
);

CREATE TRIGGER relevance_job_insert AFTER INSERT ON jobs BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_job_delete AFTER DELETE ON jobs BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_job_update
AFTER UPDATE OF company_id,title,department,location,url,raw_json,is_active ON jobs
WHEN OLD.company_id IS NOT NEW.company_id OR OLD.title IS NOT NEW.title
  OR OLD.department IS NOT NEW.department OR OLD.location IS NOT NEW.location
  OR OLD.url IS NOT NEW.url OR OLD.raw_json IS NOT NEW.raw_json OR OLD.is_active IS NOT NEW.is_active
BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_company_update AFTER UPDATE OF active,name ON companies
WHEN OLD.active IS NOT NEW.active OR OLD.name IS NOT NEW.name BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_similarity_insert AFTER INSERT ON local_similarity BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_similarity_update AFTER UPDATE ON local_similarity BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
CREATE TRIGGER relevance_similarity_delete AFTER DELETE ON local_similarity BEGIN
    UPDATE relevance_catalog_revision SET revision=revision+1 WHERE id=1;
END;
