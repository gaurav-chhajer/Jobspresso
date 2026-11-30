-- Extend the source allowlist without discarding legacy source values.
ALTER TABLE companies RENAME COLUMN career_source TO career_source_v68_legacy;
ALTER TABLE companies ADD COLUMN career_source TEXT CHECK (career_source IS NULL OR career_source IN ('synechron','hsbc','postman','cvent','zs','icici','wipro','idfc','futuresfirst','sapient','hotstar','dpworld','bofa','jpmorgan','morganstanley','barclays','nomura','pwc','google','amazon','apple','netflix','microsoft','meta','salesforce','adobe','slack','airbnb','notion','zoom','supabase','camunda','livekit','cloudlinux','clutch','fingerprint','clearer','instrumentl','xapo','sourcegraph','passion','duckduckgo','safetywing','alpaca','atticus','counterpart','happyco','metabase','paradox','superside','coinmarketcap','vrchat','raya','canonical','circle','uscreen','kindred','wishpond','kinsta','assemblyai','highlevel','gitlab','grafana','wikimedia','remote','atlassian','toptal','deel','elastic','zapier','automattic','shopify','github','drivetrain','smartworking','sprinto','jobgether','weekday','yc','apryse','twilio','ocrolus','chainguard','minio','renaissance','logicgate','faire','cengage','vgs','usergems','abnormal','cloudbeds','missionwired','patreon','teikametrics','workera','valtech','schneidergeospatial','protective','phdata','upstart','akamai','awesomemotive','docker','himsandhers','constructor','resilinc','workiva','kong','standardchartered','tiaa','nike','nielseniq','whatfix','two_dots'));
UPDATE companies SET career_source=career_source_v68_legacy;
CREATE UNIQUE INDEX companies_career_source_v68 ON companies(career_source) WHERE career_source IS NOT NULL;

-- Replace the removed Lever board while retaining company IDs and job history.
UPDATE companies SET career_source='two_dots'
WHERE name='Two Dots' AND ats_type='lever' AND board_slug='twodots'
  AND career_source IS NULL AND discovery_only=0;
