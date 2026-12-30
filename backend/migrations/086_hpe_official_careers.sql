-- Extend the source allowlist without discarding legacy source values.
ALTER TABLE companies RENAME COLUMN career_source TO career_source_v86_legacy;
ALTER TABLE companies ADD COLUMN career_source TEXT CHECK (career_source IS NULL OR career_source IN ('synechron','hsbc','postman','cvent','zs','icici','wipro','idfc','futuresfirst','sapient','hotstar','dpworld','bofa','jpmorgan','morganstanley','barclays','nomura','pwc','google','amazon','apple','netflix','microsoft','meta','salesforce','adobe','slack','airbnb','notion','zoom','supabase','camunda','livekit','cloudlinux','clutch','fingerprint','clearer','instrumentl','xapo','sourcegraph','passion','duckduckgo','safetywing','alpaca','atticus','counterpart','happyco','metabase','paradox','superside','coinmarketcap','vrchat','raya','canonical','circle','uscreen','kindred','wishpond','kinsta','assemblyai','highlevel','gitlab','grafana','wikimedia','remote','atlassian','toptal','deel','elastic','zapier','automattic','shopify','github','drivetrain','smartworking','sprinto','jobgether','weekday','yc','apryse','twilio','ocrolus','chainguard','minio','renaissance','logicgate','faire','cengage','vgs','usergems','abnormal','cloudbeds','missionwired','patreon','teikametrics','workera','valtech','schneidergeospatial','protective','phdata','upstart','akamai','awesomemotive','docker','himsandhers','constructor','resilinc','workiva','kong','standardchartered','tiaa','nike','nielseniq','whatfix','two_dots','hpe'));
UPDATE companies SET career_source=career_source_v86_legacy;
DROP INDEX companies_career_source_v68;
ALTER TABLE companies DROP COLUMN career_source_v86_legacy;
CREATE UNIQUE INDEX companies_career_source_v86 ON companies(career_source) WHERE career_source IS NOT NULL;

-- Add the verified official careers feed while retaining the catalog board.
INSERT INTO companies(name,ats_type,board_slug,career_source,active)
SELECT 'Hewlett Packard Enterprise','greenhouse','career-site-hpe','hpe',1
WHERE NOT EXISTS (SELECT 1 FROM companies WHERE career_source='hpe');
