-- Extend installed inventories only. New installations import their own CSV.
WITH additions(company, url) AS (VALUES
    ('FUTO', 'https://jobs.lever.co/futo-org'),
    ('Innovative Solutions', 'https://jobs.lever.co/innovativesol-2'),
    ('Layup Parts', 'https://jobs.lever.co/layup'),
    ('Merkle Science', 'https://jobs.lever.co/merklescience'),
    ('Portcast', 'https://jobs.lever.co/portcast')
)
INSERT INTO ats_board_catalog(platform, company_name, url, reported_live, source_sha256, imported_at)
SELECT 'lever', company, url, 1,
       '4bf478307dae2db4cfa82ec1efee7d877db0393b9973b78027acaedaf6aebbfc',
       strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')
FROM additions WHERE EXISTS (SELECT 1 FROM ats_board_catalog)
ON CONFLICT(platform, url) DO NOTHING;
