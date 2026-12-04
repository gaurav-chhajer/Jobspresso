-- Apollo's official careers page now uses jobs.ashbyhq.com/apollo.
-- Preserve its company ID, subscriptions and historical Greenhouse postings.
-- The retired catalog URL must not inherit the replacement source's success.
UPDATE ats_board_catalog SET company_id=NULL
WHERE platform='greenhouse'
  AND url IN ('https://boards.greenhouse.io/apolloio','https://job-boards.greenhouse.io/apolloio')
  AND company_id IN (SELECT id FROM companies WHERE name='Apollo.io'
    AND ats_type='greenhouse' AND board_slug='apolloio' AND career_source IS NULL);

UPDATE companies SET ats_type='ashby',board_slug='apollo'
WHERE name='Apollo.io' AND ats_type='greenhouse' AND board_slug='apolloio'
  AND career_source IS NULL AND catalog_board_id IS NULL;
