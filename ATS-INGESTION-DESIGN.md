# Scalable ATS catalog ingestion

Status: design approved on 2026-12-03; implementation and full-catalog verification are not complete.

## Verified starting point

- The live catalog contains 33,061 unique board URLs across eight platforms.
- Its CSV reports 1,517,469 jobs; these counts are observations, not current coverage guarantees.
- 1,210 URLs have no recorded live status, including 314 Workday tenant roots without a site path.
- 213 boards have exact links to existing company IDs.
- The existing direct-feed worker has 306 companies and a safety limit of 1,000 per catalog response.
- Existing company storage accepts only Greenhouse, Lever and Ashby in its ATS constraint.
- Existing jobs require a real company foreign key. Unsupported boards must not be labelled as another ATS.
- The hosting quota previously caused SQLite write failures. Full feeds must not be copied indiscriminately to hosting.

## Data flow

1. Page through the existing catalog using authenticated worker endpoints and stable board IDs.
2. Keep a durable local SQLite queue keyed by board ID and canonical URL fingerprint.
3. Fetch using platform-specific public listing adapters. Four downloads at most may run concurrently; each owns its HTTP session. Queue updates and hosted writes remain serial.
4. Validate identity, URL ownership, pagination and advertised counts before declaring complete coverage. Distinguish an empty valid board from an unavailable or invalid response.
5. Apply existing account title, location and eligibility rules locally. Keep downloaded full feeds transient and bounded; transfer eligible candidates in bounded, idempotent batches.
6. Resolve or create the real company identity only after verification. Preserve existing IDs, subscriptions, jobs and activation choices. Keep catalog-managed feeds separate from the legacy direct-feed catalog limit.
7. Send eligible jobs to the existing hosted matching queue. Continue using the deployed deterministic scorer and its strict result validation.
8. Publish per-board verification, transfer and coverage observations. Only an acknowledged transfer advances durable progress. Unknown, blocked and incomplete sources remain visibly unresolved.

## Required changes

- Add paginated catalog work, acknowledgement and profile operations under the existing bearer-authenticated worker boundary. Preserve request/body limits and reject browser cookies.
- Extend company ATS storage to the eight actual platform names. SQLite requires a transactional table rebuild for its CHECK constraint. Preserve every legacy column, row, index, company ID, sequence and foreign-key relationship; verify a restored backup first. Never disable foreign-key enforcement.
- Add a catalog-management relationship so the legacy worker continues handling its existing 306 feeds independently.
- Add separate local durable queue and bounded payload spool ownership, cancellation, startup recovery and shutdown handling.
- Implement adapters for regional Greenhouse and Lever, Ashby, BambooHR, Recruitee, SmartRecruiters, Workable and Workday.
- Use Recruitee's public XML offer feed rather than relying on the JSON careers API: its official authentication documentation announces mandatory company-scoped tokens from 2027-02-10 and explicitly excludes XML feeds from that requirement. The live public XML canary currently returns an `offers/offer` structure; validate the actual schema rather than assuming the separately documented job-board export schema.
- Keep Workable widget requests on `apply.workable.com`, matching the existing verified adapter. The same widget path on `www.workable.com` returned 404; the correct origin returned two jobs matching the canary CSV row.
- Discover Workday sites only from official source evidence; never invent a tenant-root site name.
- Paginate company selection and administrative summaries before exposing tens of thousands of active companies to existing forms or queries.
- Add an explicit scorer-contract preflight to prevent a worker/server version mismatch from repeatedly blocking the scoring queue.

## Verification and rollout gates

The final offline all-board rehearsal preserved 671 companies, 35 existing columns,
28 indexes and all dependent counts with foreign keys enabled. Adding metadata and
company identities for all 33,061 boards grew SQLite by 16,498,688 bytes. Hosting
used 456,296 KiB before a fresh backup against a 512 MiB quota. Catalog posting JSON
therefore has a 16 MiB aggregate budget; capacity rejection retains the exact local
transfer journal and remains a visible unresolved failure. Metadata refresh targets
24 hours, with a 48-hour stale threshold. Existing feeds retain their 30-minute
refresh and one-hour stale threshold. Both download loops share four slots; hosted
writes and receipt handling remain serial.

1. Offline fixtures cover all eight adapters, EU regions, pagination drift, missing IDs, duplicates, empty boards, timeouts, 429 responses, cancellation and hostile redirects.
2. Migration rehearsal on the restored database must preserve all company records, dependent row counts, indexes and foreign keys. The rebuilt table must reject invalid ATS values.
3. Queue tests cover restart, uncertain writes, lost acknowledgements, source changes and bounded memory/spool behavior.
4. Selective transfer tests prove that existing account filters and subscriptions remain authoritative and that unverified/incomplete listings cannot retire existing jobs.
5. Run the complete test suite and production preflight, then a small live canary for each platform.
6. Start the durable catalog pass only after canaries pass. Reconcile every one of the 33,061 board IDs against a terminal verification/transfer outcome; do not equate a running queue with complete coverage.
7. Report unavailable boards and source inconsistencies explicitly. Complete fetching for every board cannot be claimed while any board remains unverified, failed or coverage-incomplete.

## Operational invariants

- No increase to the legacy 1,000-company response limit.
- No new paid service, dependency or administrator requirement.
- No private resume text or complete provider responses in logs.
- No weakening TLS, authorization, validation, result version checks or database constraints.
- No automatic deletion of backups, uploads, resumes or existing jobs.
- A source being unavailable is not a successful empty fetch.
- Fetch success, eligible-job transfer and resume scoring are separate observable outcomes.

## Official adapter references

- Greenhouse public board API: https://docs.greenhouse.io/job-board.html
- Lever regional postings API: https://github.com/lever/postings-api
- Ashby public board API: https://developers.ashbyhq.com/docs/public-job-posting-api
- SmartRecruiters posting endpoints: https://developers.smartrecruiters.com/docs/endpoints
- Recruitee authentication deadline and XML scope: https://docs.recruitee.com/reference/authentication-1
- Recruitee public feed URLs: https://support.recruitee.com/en/articles/8213076-faq-api
- Workable public careers API: https://help.workable.com/hc/en-us/articles/115012771647-Using-the-Workable-API-to-create-a-careers-page
- Remaining provider shapes must be verified against official boards and the repository's existing adapters before implementation; unverified endpoints are not specifications.
