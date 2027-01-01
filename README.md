# Jobspresso

Migration `066_verified_review_boards.sql` adds the 21 live boards reviewed from
`needs_review_boards.csv`; the resolved catalog is in
`data/boards/verified_review_boards.csv`. Employer identities are matched by
verified board or confirmed YC employer slug, preserving unrelated namesakes.
Both Porter boards remain separate: Porter Cares and Porter Works. Existing
company IDs, saved jobs and subscriptions are retained. Back up before migration.

Migration `065_verified_discovery_boards.sql` imports the 105 boards listed in
`verified_boards_discovery.csv`. It upgrades matching discovery-only company
records in place, preserving IDs, saved jobs and subscriptions, and inserts
missing companies once. Patreon retains its registered Ashby adapter. Back up
the database before applying migrations; the import itself makes no network calls.

YC startup jobs use the existing shared-pool fetch and worker sync. Public YC role/location pages are collected without Tavily; stable YC job IDs are stored under each startup's employer identity. These curated pages are additive observations, not a complete vacancy feed: missing listings never close saved jobs. Existing senior-role eligibility filtering still applies. Full descriptions are fetched from public job pages when scoring needs them. A local fetch seeds the `yc` catalog entry; hosted workers require the updated server and catalog sync before fetching YC.

Hosted description updates verify YC job IDs, employer identity and YC URLs against the startup record. Optional web-discovery failures are logged and not replayed; direct career feeds continue through the existing partial-failure policy.

Jobspresso tracks company openings, evaluates resume fit with deterministic scoring, and lets users review evidence, manage applications, and receive eligible match digests. The authenticated Flask app keeps scoring independent from optional LLM explanations.

The live UI is rendered from `frontend/templates/` with assets in `frontend/static/`. `frontend/jobspresso.zip` is the updated student/admin visual reference; `frontend/jobspresso_ui/` preserves the earlier reference. The Flask pages reuse the design while retaining server-side routes, forms, and data. Demo handlers and local-storage data do not power the authenticated app. See `frontend/README.md` for the source-of-truth map, migration requirements, and offline admin/UI checks. Local review outputs and older static previews are archived under `not needed/` and are excluded from git.
To activate real automatic emails, run the same command without `-WhatIf` and
confirm its prompt. Store `GMAIL_APP_PASSWORD` and `DIGEST_FROM_EMAIL` in persistent
Windows User/Machine environment variables first, then sign out/in so scheduled
processes inherit changes. No credentials are stored in the task definition.
Inspect or disable **Jobspresso Email Digests** in Windows Task Scheduler.
The computer must be awake and you must be logged in; this is not an always-on
hosted service. This task sends saved scores only: fetching/scoring must still
be run separately.

Automatic sends create `data/email_schedule.paused` before attempting delivery.
Success removes it; errors or crashes leave it to prevent automatic retries of
uncertain sends. Review Gmail Sent and the local send log before clearing it. After
confirming no accepted-but-unrecorded email exists, remove the marker to resume:

```powershell
Remove-Item -LiteralPath .\data\email_schedule.paused
```

If an email was accepted but not recorded locally, reconcile its included jobs
first; do not clear the marker and resend blindly. The task result is nonzero
while paused. No bounce/inbox-delivery tracking is implemented.

The hosted email worker also checks for accounts that are still missing email
verification or a resume. It sends one reminder at least 24 hours after signup
and records the attempt before delivery, so uncertain reminders are not retried.
The reminder is sent only once per email address and asks users to request a new
sign-up code if the original code expired.

## Local MCP job search

The StudentConnect MCP server searches active listings in `data/jobs.db`. It
returns title, company, location, and the application URL from the shared catalog.
The SQLite connection is read-only. Search matches a literal phrase in the
title, company, or location and returns up to 20 listings, newest first.

Install the repo dependencies with
`.\.venv\Scripts\python.exe -m pip install -r requirements.txt`. Add this entry
to your Codex MCP configuration, adjusting the two absolute paths for your checkout.

```toml
[mcp_servers.studentconnect]
command = 'C:\path\to\StudentConnect\.venv\Scripts\python.exe'
args = ["-B", "-m", "backend.mcp_server"]
cwd = 'C:\path\to\StudentConnect'
```

Open a fresh Codex session and ask it to use StudentConnect's `search_jobs` tool
to find listings matching `Python`. The existing local database must already be
initialized and populated. Flask can be stopped while using the tool.

## Hosted MCP connections

After backing up the database and applying migration `075_admin_mcp_tokens.sql`
with the normal migration command, open **Admin → MCP connections** on the
configured HTTPS site. Generate a personal token and follow the instructions on
that page for Claude or Codex. The endpoint is `/mcp` and accepts bearer
authentication over Streamable HTTP. Each admin can have one active token.
Replacement, revocation, and an account session reset invalidate the previous
credential. Only the token hash is stored.

## Storage and migrations

SQLite is retained for local use. Personal records are linked to `user_id`, while
jobs/companies are shared. Database access is centralized enough to plan a later
PostgreSQL migration; that migration is not implemented yet. SQLite-specific SQL
will need adaptation and testing.

A pre-change backup is at `data/backups/jobs-before-web-flows.db`. Migrations run
transactionally and record checksums; never edit an already applied migration.
Back up the database before future migrations. Rollback of this change means
restoring a backup after explicitly considering any newer user data; there is no
automatic destructive rollback command.

## Configuration and scoring

Read API credentials from process environment variables. `.env.example` lists
placeholders; the application does not automatically load `.env` files. Keep
credentials, resume files, and populated databases out of Git. The hosted WSGI
entry point explicitly loads a private `.env`; local module commands do not.

Install the local requirements and prepare the pinned CPU embedding model once:

```powershell
.\.venv\Scripts\python.exe -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.14.1+cpu
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe -B -m scripts.prepare_similarity --download
```

Resume/JD extraction, taxonomy matching, section embeddings, experience, education,
and seniority scoring run locally. The versioned score cache includes resume/JD
hashes, scorer and weights versions, embedding revision, and scoring date. Results
include component scores, source-line matches, missing must-haves, and hard-cap
flags. `POST /score` returns the same structured result for a signed-in user and
requires the session CSRF token in `X-CSRF-Token`.

The optional `llm_explanation: true` request never sends resume text or changes the
numeric score. It uses the configured Groq, Gemini, Cerebras, then Ollama chain;
providers are skipped until model names and explicit RPM/daily request/token budgets
are configured in `.env`; each user can request at most three uncached explanations
per UTC day. Output is schema-checked, retried once when invalid,
logged without prompt text, cached on success, and falls back to a local template.
Scores are cached separately from explanations. Run
`python -B -m scripts.run_deterministic_eval` to compare local shadow results with
the private legacy-score reference; that comparison is diagnostic and does not
reward scores for being larger. For reviewed calibration, pass `--human-labels`
with JSONL rows containing `job_id` and `human_score` (0-100); the report includes
Spearman correlation, mean absolute and signed error, and disagreement at the
60-point cutoff. To create an unscored review template without overwriting an
existing file, pass `--prepare-labels path.jsonl` and fill in each `human_score`
after reviewing the resume against that job. Thirty or more reviewed pairs are
needed for the harness to mark human evaluation ready; empty templates are not
ground truth. Compare a feature ablation against the same reviewed labels with
repeatable `--ablation NAME=PATH` options; each variant reports the same error,
rank, and 60-point cutoff metrics. Review recurring unknown JD terms weekly with
`python -B -m scripts.review_unmatched_skills`; approve aliases by editing the
versioned taxonomy at `backend/taxonomy/skills.json` and rerun the evaluator.
The current `skills-v12-esco-1.2.0` taxonomy preserves the curated project skills
and directional implications, with a small reviewed set of exact English aliases
from ESCO. Broader ESCO terms were not enabled as automatic matches because that
would add ambiguous and overly general requirements without human validation.
The deterministic-v18 scorer also recognizes explicit developer-tooling,
infrastructure, workflow-automation, AI, and software-lifecycle capabilities.
CI/CD supplies partial transferable evidence for developer tooling, automation,
and lifecycle work; it does not prove coding-agent, monorepo, or cloud-development
environment experience. GitHub Actions counts as CI/CD only with build/deployment
context. Sentence verbs and ordinary pronouns (such as "You" and "Your") are
excluded from unknown skills, even beside technical vocabulary. Inline skill
headings are treated as structure, preserving required versus optional context.
Skill chips list named gaps; unmet requirement sentences appear in clause evidence. Unassessed clauses
remain listed for manual review. Qualification introductions are not scored.
Each score also reports clause-level evidence as supported, partial, no evidence
detected, or manual review, with the resume text that triggered each detected
match. Parser coverage counts clauses the parser mapped; it does not indicate
how strongly the resume supports those clauses.
The local `weights-v3-clause-rubric` revision uses required skills 30, preferred
skills 10, experience/scope 30, evidence-grounded responsibility alignment 20 and
education 10. Without validated optional skills, their ten points remain in the
skills budget: 40/0/20/30/10 in response-field order. Unique mapped skill clauses
receive equal weight, so repeated clauses cannot inflate their share. Every
mandatory duration must be met; duration fit uses the weakest mandatory ratio.
The legacy `semantic` field now measures mapped responsibility evidence directly.
Topical cosine does not create or erase capability evidence.
The legacy `education_title` field measures education only; seniority affects
experience/scope instead. Existing response fields and storage shapes are retained.
Returned component weights and points describe the calculation for that posting.
`Bonus` headings introduce optional skills, retaining their lower 10-point weight
within the 40-point skills budget. Location/remote sections and ATS tags such
as `#LI-Remote` are excluded from requirement coverage and skill evidence; location
and benefits sections are also excluded from semantic similarity. Location text
does not supply education or seniority requirements. A/B testing and audio
playback/streaming are explicit capabilities; speech recognition alone does not
establish playback or streaming experience. Build, test and release pipelines
are recognized as CI/CD evidence. These parser changes are versioned separately.
These rules invalidate previous scoring caches but do not overwrite saved scores
or establish human calibration of the resulting number.
The local calibration revision recognizes common qualification headings,
"preferably" clauses, and illustrative language/framework alternatives. Project
technology headers receive project credit when followed by a work description;
an unsupported stack list alone does not. Employer mentions of Figma do not prove
Figma tool experience. Explicit required skills without demonstrated relevant work
receive no default experience credit. Missing mandatory education now caps the
score at 30; preferred education does not trigger that cap. These are provisional
rules, not a production accuracy certification.
Degree abbreviations distinguish ordinary "be"/"me" from BE/ME; flattened
qualification clauses and Unicode year ranges retain their required context and
lower bounds. iOS does not match Android. Recruiting and debt-collections skills
are explicit curated capabilities, not inferred from engineering or ATS familiarity.
Demonstrated language use supports generic programming; other directional transfers
retain conservative partial credit. A single scope ceiling replaces additive tenure
deductions, preserving the existing mandatory-education and specialist caps.
Current-degree requirements additionally require evidence of relevant enrollment:
an education date range covering the scoring month or an explicit current-study
statement. A completed degree alone does not establish enrollment. Missing evidence
caps the provisional score at 40 and is shown as no evidence, rather than a claim
that the applicant is ineligible. Education-bearing resumes use dated cache keys
so eligibility is reassessed as dates pass. Bracketed tenure ranges and explicit
management, game-development, wireless and backend capabilities are recognized.
Customer-success, account-management, program-management and embedded-system
requirements are explicit capabilities; generic AI or Android experience does not
establish them. Preferred tenure evidence is evaluated without requiring a mandatory
tenure clause. A preferred startup context does not make the preceding required
duration optional. Compound qualification headings, `3-to 5 years` ranges, degree
abbreviations and recruitment-fraud section boundaries retain their source context.

The private 2026-11-16 calibration snapshots and per-job comparisons are under
ignored `data/gaurav-calibration-20261116/`. Frozen reference scores are model
judgments for one supplied resume, not employer ATS scores or independent human
labels. The initial three development passes reduced mean absolute error from 15.5 to 9.15;
the unchanged scorer then achieved only 4/20 within five points on holdout, with
15.7 mean absolute error and a longest streak of two. The twenty-consecutive-job
acceptance criterion remains unmet. Those holdout jobs are now consumed and must
not be presented as unseen validation for subsequent changes. The local harness
uses stored full descriptions, separate caches, and blocks network calls; Groq
requirement assistance is omitted, so deployed behavior with that assistance is
not certified. Preserve the private snapshots before running the task-specific
`python -B -m scripts.evaluate_gaurav_calibration` harness with a fresh output path.
Subsequent rounds and the approved clause-level redesign are recorded privately
in that directory. Consumed-pair replays are development checks, never new unseen
validation, and the original labels remain frozen.
The most recent untouched validation batch before these parser/eligibility fixes
achieved only 5/20 within five points, with mean absolute error 13.95 and a longest
streak of two. The local redesign therefore remains experimental; it has not
met the requested acceptance criterion or demonstrated production accuracy.
On 2026-11-17, v18/parser24/taxonomy12 passed 1,268 application tests. Its consumed
120-job replay achieved mean error 6.97 and 66/120 within five points, but a fresh
20-job batch achieved mean error 14.75, 8/20 within five and a longest/ending streak
of four. See the private `CONTINUATION-v18.md` and `comparison-v18-140.csv` artifacts.
A separately approved local NLI-model experiment failed its frozen evidence gates
and was not integrated. Available model files do not imply that the scorer uses
them; the new candidate remains excluded from application scoring.
The user subsequently replaced the consecutive-job criterion with a larger
entry-level comparison, allowing all qualifying stored jobs when fewer than
10,000 were available. The resulting 62-job cohort included 44 new jobs.
Offline replay of the last confirmed deployed v10 source had mean absolute
error 16.60, versus 8.61 for unchanged v18, 9.00 for the NLI-assisted v18
experiment, and 10.21 for a later score-calibration mapping. On the 44 new jobs,
v18 had mean error 9.02 versus v10's 16.09. The user selected unchanged v18 for
release; neither NLI nor the later mapping is part of it. These remain estimates
against model-generated references for one resume, not production certification.
`matching_extraction.validate_skill_candidates` is the shared skill boundary:
accepted labels must resolve to the reviewed catalog and have contextual alias
evidence in the original JD clause. Accepted records retain their source text and
line. Parser results and model suggestions pass through the same boundary.
Unknown technologies remain in the existing unmatched-term review workflow and
their clauses stay visible for manual review. They do not enter skill denominators,
missing-skill lists, hard caps, or raw resume-phrase matching. Reviewed aliases can
be added to the versioned taxonomy after human validation. Model labels cannot
invent catalog skills absent from the clause. Fuzzy scoring uses recognized
catalog skills only; unknown-label similarity proposals are review-only. This
policy applies to saved-job scoring, the scoring API, and public-dataset evaluation.
The parser/scorer versions invalidate old caches; existing saved scores still
require an explicit refresh after deployment. The authenticated
`/internal/worker/rescore-deterministic` operation marks active saved scores stale
in bounded batches and queues their users for the deterministic worker. Numeric
response fields are retained.
This service uses the ESCO classification of the European Commission. The
Jobspresso taxonomy is an adapted version of selected ESCO labels.

The complete English ESCO skill catalog is also kept in
`backend/taxonomy/esco-review-catalog.json` for review only. It never participates
in automatic scoring. Rebuild it from the verified local RDF archive with
`python -B -m scripts.build_esco_review_catalog`. The catalog preserves concept
URIs and exact alternate labels and is distributed under CC BY 4.0 with European
Commission attribution. ESCO skill pillar data is licensed CC BY-SA 4.0; changes
to ESCO-derived content remain subject to that license. Run
`python -B -m scripts.run_weekly_alias_review` to
write a dated report under ignored `data/taxonomy-review/`; exact ESCO label hits
are suggestions, not approved aliases. On Windows,
`scripts/install_alias_review_schedule.ps1 -WhatIf` previews a separate Sunday
task; running the script registers that task for the current Windows user.
Users can rate a saved score as helpful or not accurate on its job detail page;
the owner reviews aggregate and recent score ratings at `/admin/feedback`.

### Public human-ranking benchmark

The optional local-only benchmark can evaluate ordering against the first 30
anonymized resumes and five vacancies in the GPL-3.0
[vacancy-resume-matching-dataset](https://github.com/NataliaVanetik/vacancy-resume-matching-dataset).
The archive belongs in ignored `data/benchmarks/`; do not commit its resumes or
vacancy text. Two independent annotators rank the five vacancies for each of 30
resumes (rank 1 is best). Run it after preparing the local embedding model:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.evaluate_vanetik_rankings
```

It reports mean Spearman rank correlation against each annotator and their
inter-annotator agreement. This is a ranking-only check: it cannot calibrate a
0-100 score or the 60-point email cutoff. The annotators show limited agreement,
so treat the results as a diagnostic, not a quality gate. The separate
`dev6565/resume-ats-score-v1-en` dataset is algorithmically scored and its
downloaded CSV uses the documented ` SEP ` delimiter. Run the complete 6,374-pair
stress evaluation locally with:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.evaluate_ats_reference
```

It reports rank correlation, score error, and disagreement at 60 against the
dataset's own score. Those values are algorithmically derived from semantic
similarity, not human fit judgments, so their threshold flips do not calibrate
the 60-point email cutoff. The dataset card also describes its scores as
algorithmic and states Apache-2.0 licensing. See the
[dataset card](https://huggingface.co/datasets/dev6565/resume-ats-score-v1-en).
Dataset citation: Vanetik and Kogan, "Job Vacancy Ranking with Sentence
Embeddings, Keywords, and Named Entities," *Information* 14(8), 468 (2023),
[doi:10.3390/info14080468](https://doi.org/10.3390/info14080468).

Deterministic model caches live in the ignored `data/local_similarity_cache.db`.
The dashboard stores the deterministic component breakdown in the additive
`031_deterministic_breakdown.sql` score column. Back up the database, then run
`python -B -m backend.migrate`; existing Groq evaluation rows are retained and
continue to be readable. This is a fit estimate, not an employer ATS score or
hiring probability.

To replace stale scores for active jobs, first preview with
`python -B -m scripts.backfill_deterministic_scores`. It refuses the entire batch
if any new score is below its saved score. Add `--apply` only after the preview
passes; the command creates and integrity-checks a unique backup before updating
scores atomically.

`GMAIL_APP_PASSWORD` and `DIGEST_FROM_EMAIL` are needed for authenticated Gmail
delivery. Storing email preferences alone does not schedule delivery.

## Unified fetch, score, and email pipeline

`scripts.run_pipeline` is one complete cycle for a scheduler on the **same machine
and database as the website**. It does not start a background thread in Flask.
Initialize/migrate the database, prepare the local scoring model, and configure
Gmail before enabling it.

Preview existing due matches without fetching, scoring, writing data, or sending:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_pipeline
```

Execute a real cycle (makes external requests and sends due emails):

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_pipeline --run
```

The cycle seeds known boards, fetches active boards, then scores only verified
active accounts with a nonempty saved resume. Company subscriptions and existing
role/location/type filters apply. Current scores are skipped. Accounts least
recently scored run first, with up to five evaluations per account and twenty
total per cycle; `--max-scores 1` through `--max-scores 100` changes the total
budget. Scoring itself makes no provider requests. Pending work continues next cycle.
Inputs are rechecked under a write transaction before saving a score.
Title normalization reuses at most 4,096 immutable results per process to reduce
repeated queue scans; role constraints and matching order remain unchanged.

### Matching triggered by user changes

The additive `004_matching_tasks.sql` migration adds one durable task per user
and initializes tasks for existing active verified accounts. Back up the database
before running `python -B -m backend.migrate`; applied migrations stay unchanged.
Company selection/removal and matching-preference changes enqueue work in the
same transaction as Settings. Resume changes enqueue work with the saved version.
Unchanged saves and email-only preference changes do not enqueue new matching.
New/changed posting snapshots discovered by the pipeline queue following users.

Repeated changes coalesce into the existing task. A revision protects newer edits
from completion of older work. Task statuses are shown only to the signed-in user:
pending, in progress, complete or failed. Accounts without resumes remain pending
until a resume is saved. Budget-limited work remains pending; interrupted running
tasks are reclaimed on the next worker run under the existing process lock.
Failed matching is retried on the next worker cycle with the existing limits.

Process queued tasks without checking unrelated boards or sending emails:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_pipeline --run --matching-only
```

Omit `--run` to preview the number of ready tasks without external calls or writes.
This mode checks current openings at each queued user's selected companies and
then scores missing/stale eligible matches. It processes up to 100 ready user
tasks per cycle, using the same scoring budgets as the full pipeline. Existing
current scores are reused, including when following a company again. Empty
company selections finish without scoring. Failed board refreshes retain old jobs
and mark matching failed rather than claiming that all openings were checked.

The local matching-only worker needs the local model but not Gmail; it can run while
email delivery is paused, leaving the email pause marker untouched. The normal
`--run` cycle also consumes these tasks, fetches new postings and sends due digests.
User requests only save tasks; they do not launch an unowned thread or make LLM
calls in a Flask request. Refresh a page after a worker run to see updated status.
Use a supported scheduler for periodic matching-only cycles and full cycles;
the worker exits after each batch, so it need not run continuously. Without a
scheduler or an explicit worker invocation, pending tasks will not process.

Emails use the existing daily/weekly cadence, timezone, minimum score, selected
companies and unsent-job rules, with up to five matches per digest. A successful
empty board closes its old jobs. Malformed response shapes are rejected rather
than treated as empty boards. Failed boards retain old data and are excluded
from scoring and email for that cycle; successful boards continue. All-board
failures skip scoring/email. Local model failures retain completed scores; valid
current scores may still be emailed. Partial failures return exit code 1 for monitoring.

`data/pipeline.lock` prevents simultaneous unified cycles and automatically releases
its OS lock on exit/crash. The file remains. Run only one pipeline scheduler and
avoid running standalone fetch/score commands concurrently. Existing
`data/email_schedule.paused` protection also applies: uncertain delivery leaves
the marker and prevents future cycles until the owner reviews Gmail Sent and
send records. Do not automatically remove that marker or retry uncertain sends.

For **paid PythonAnywhere scheduling**, configure an hourly task with this Bash
command (adjust the home path if needed):

```bash
cd /home/GauravChhajer/StudentConnect && .venv/bin/python -m dotenv -f .env run --no-override -- .venv/bin/python -B -m scripts.run_pipeline --run
```

This loads the hosted private configuration before importing the pipeline. An
hourly scheduler delivers on the first run after each user's chosen time, not
necessarily at that exact minute. Its next cycles also pick up new accounts,
resumes, preferences and jobs. Check task logs for errors and backups/storage.
New free PythonAnywhere accounts have no scheduled tasks. The free GitHub worker
below can automate the hosted site instead. Windows scheduling against the local database
does not process accounts stored in the separate hosted database. The existing
Windows email-only installer remains unchanged and does not fetch or score.

### Run frequent hosted checks from your computer

Administrators have a default-off Settings checkbox, **Only India-based jobs or
remote jobs open to India**. Enabling it restricts that administrator's job-detail
fetching and scoring to India locations and remote roles explicitly permitting
India or worldwide work. Unspecified remote eligibility is excluded; explicit
country restrictions take precedence. Eligibility is checked again after job
details resolve. This is a conservative text-based filter, not confirmation of
work authorization. Shared catalogue ingestion stays global. Other accounts keep
their own preferences; server-side account roles control access to this option.
The toggle uses existing preferences storage and requires no migration.

#### Role-title discovery with Tavily

To diagnose an empty Groq queue, run the read-only report against the authoritative
database with the same Python environment and `GROQ_MODEL` as the web app:
`python -B -m scripts.diagnose_groq_queue /absolute/path/to/data/jobs.db`.
It reports per-account exclusion counts for current scores, subscriptions,
employment/seniority, role/location/stipend preferences (including administrator
India-only eligibility), and role-family aliases.
It does not print resumes, preferences, job descriptions or credentials, insert
temporary jobs, change filters, make provider requests, or send emails. A local
database report does not establish the cause of an empty hosted queue.

Migration `067_matching_title_index.sql` adds a covering index for the matching
queue's title shortlist, avoiding reads of full posting payloads at that stage.
Back up the database before applying it with the existing migration command.
The index preserves postings, scores, and matching eligibility rules.

Scheduled production fetching uses the company roster. Broad discovery remains
available through manual cloud-worker runs. Set `TAVILY_API_KEY`,
`TAVILY_API_KEY_2`, and optionally `TAVILY_API_KEY_3` in the manual worker's process
environment to enable Tavily. Blank slots are skipped. The worker
selects the first configured key with monthly credit remaining, charging its slot
in the hosted database before the request. Each key must have an independent
1,000-credit allowance. Keep configured keys in the same order and do not replace
them mid-month: accounting belongs to persistent slots, not secret key values.
Restarts retain usage. Failed requests remain charged and are not replayed.

Selecting **Any available company** enables broad discovery for that account.
Each query contains only one title alias from its current resume-supported role
families (or explicitly edited role families). No resume text, evidence, name,
email, location or other preferences are sent to Tavily. A separate domain filter
rotates through LinkedIn, Indeed, Wellfound, Greenhouse, Lever, Ashby and HiringCafe
(`hiringcafe.com`). Titles and eligible accounts rotate persistently too.
Selected-company accounts do not trigger broad searches; existing company feeds
continue and matching stays restricted to their selected employers.

The [Tavily free plan](https://help.tavily.com/articles/8298987937-billing-credits-usage-limits)
provides 1,000 credits/month; basic searches cost one credit. This worker uses
basic searches only, with at most ten leads per call and 300 seconds per fetch pass.
An authenticated hosted reservation commits **before** each provider request.
The daily cap is `1000 * configured_key_count // 30`: 33, 66, or 100 searches
across all accounts. Each key also has a hard 1,000-reservation calendar-month
cap; exhausted slots are skipped in favor of the next configured key. Tavily
HTTP 432/433 quota rejections mark that slot exhausted until the next calendar
month and continue with a new reservation on the next slot. Timeouts, HTTP 429,
authentication errors and other provider failures stop the pass without replay.
Migration 036 charges
historical aggregate monthly usage to each key conservatively because old
reservations did not identify their key. Deploy the additive migration with the
existing backup process before restarting updated PC workers. Older workers
retain the single-key daily cap. Daily and calendar-month boundaries
use Asia/Kolkata. Reservations count even after a timeout, crash, cancelled run or
invalid response and are never automatically refunded or retried. Restarting the
PC does not reset usage. These limits account for this deployment's reservations,
not previous credit usage, other applications, or a differently aligned provider
billing period; check the Tavily dashboard for the account's actual balance.
The previous per-company Tavily loop is replaced rather than given a second budget.
Search uses the [Tavily Search API](https://docs.tavily.com/documentation/api-reference/endpoint/search).

Leads must stay on the searched platform, without redirects or login/CAPTCHA
bypasses. A single JSON-LD `JobPosting`, an employer name, usable full description,
valid metadata and an unexpired declared timestamp are required. Search snippets
are never treated as job descriptions. Pages without this evidence are logged
and counted as unverified; JavaScript-only or inaccessible pages may therefore
produce no verified postings. Searching a platform does not guarantee coverage.
Each reservation retains its platform, outcome, verified/rejected counts and saved
count in `tavily_searches`; worker logs report the same coverage without private
resume content. Existing ATS results remain authoritative.

Verified postings use authenticated discovery-result ingestion and enter the
normal preference/title filtering and Groq scoring queue. Newly found employers
are saved with `discovery_only=1`; they are selectable but are never fetched as
guessed ATS boards. Identical employer/title/location/description discoveries are
deduplicated across platforms; matching URLs prefer existing ATS records. This
cannot identify every cross-platform repost with different wording or URLs.
Changed account inputs discard outdated results without refunding a reservation.
Result saves are atomic and repeated acknowledgements do not duplicate jobs.
Partial/failed searches never close saved jobs. Tavily-only observations
remain active until closure is independently confirmed; they are not a complete
snapshot of openings. Search failures are reported without discarding successful
ATS snapshots. Before upgrading, stop the old worker so its unmetered search loop
cannot run alongside the new version. Free enough hosted account disk quota for
a full database backup, deploy the new hosted code, and run the backup-producing
`python -B -m scripts.seed_companies` in the hosted application environment. It
applies additive migration `025_web_discovery.sql` and retains existing data.
Reload the hosted app, then update and restart the PC worker. An older hosted app
does not support the new reservation endpoints. No live Tavily calls are part of
offline tests; no new dependency or scoring provider is introduced.

`scripts.watch_hosted_jobs` runs on your PC against the PythonAnywhere database.
It defaults to **deterministic fit scoring** with the pinned local embedding
model. Full score breakdowns are saved in the hosted score table and displayed
on the dashboard. It needs `requirements-local.txt` and the prepared model on the
PC. For a resume without a saved role-family profile, the worker tries Gemini
when configured and falls back to Groq for suggestions. It sends redacted resume
lines. When neither provider supplies categories, the worker uses saved
preferences and the usual eligibility filters to score stored openings. The
fallback is saved for the current resume, so it does not retry on each batch.
The local scorer can also request Groq
review of unresolved clauses with up to two matching resume lines per clause.
The reviewer tries configured key slots 1 through 7 and reuses source-validated
terms for identical clauses in the private SQLite cache. Only locally verified
catalog skills can affect scores. Job cards show supported, partial and missing
evidence while unresolved review labels stay internal. Use
`--provider groq` for the prior scoring path or `--provider similarity` for the
separate relevance-only ranking mode. `--fetch-only` fetches without scoring or
email. This change does not deploy or restart the hosted site.

Publish the reviewed source through your normal deployment process. The
migration-aware deploy script backs up the hosted SQLite database and applies
pending migrations, including `031_deterministic_breakdown.sql`, before reloading;
existing Groq scores and evidence are retained. If the hosted checkout still has the older deploy script, follow
the one-time bootstrap instructions in the deployment section below. The hosted
`score` endpoint accepts validated deterministic results; the legacy
`similarity/work`, `similarity`, and `email/similarity` endpoints remain available
for relevance-only rankings. An older server without migration 031 cannot save
deterministic breakdowns. Install only `requirements.txt` on the host: the
embedding model runs on your PC, not in PythonAnywhere's web process.

Configure the existing `STUDENTCONNECT_BASE_URL` and `STUDENTCONNECT_WORKER_KEY`
(matching the private hosted value) in your private local `.env` or process
environment. Local mode needs no Groq key. Never paste keys into commands or
logs. Resume text is processed on your PC and is not sent to a model service.
Private, user-scoped resume embeddings and extracted skill mentions are cached
in ignored `data/local_similarity_cache.db`; raw resume text is not stored there.
JD embeddings are shared between users. Treat vectors as private data too.

Prepare the CPU dependencies and pinned, public Apache-2.0 model on the PC:

```powershell
.\.venv\Scripts\python.exe -m pip install --index-url https://download.pytorch.org/whl/cpu torch==2.14.1+cpu
.\.venv\Scripts\python.exe -m pip install -r requirements-local.txt
.\.venv\Scripts\python.exe -B -m scripts.prepare_similarity --download
```

The explicit download uses no resume data and stores the model beneath
`data/models/`. Normal scoring loads only local files and fails with setup
instructions if the model is missing; it never silently downloads or uses Groq.
The model revision and scoring version participate in cache keys. The local
embedding/result caches each retain at most 50,000 entries, evicting older
insertions. Repeated text reuses cached embeddings, and resume caches include
the user ID. Result keys include user ID, resume-text hash, JD-text hash, model
revision and scoring version. Preference changes are rechecked on the server.

Long documents are split into overlapping tokenizer-sized chunks rather than
silently truncated to MiniLM's default context. Normalized chunk embeddings are
averaged and normalized again. Recognized skill names are compared locally;
mentions are not proof of proficiency, required qualifications, or eligibility.
The relevance index uses 70% nonnegative cosine similarity and 30% skill mention
overlap; with no recognized JD skills it uses semantic similarity alone. This
initial weighting is not a calibrated hiring prediction.

Open **Local similarity** in the sidebar (`/jobs/local`) to review rankings.
Changed resumes, preferences or posting content hide obsolete results until
rescored. Inactive jobs and unsubscribed companies are excluded. The local
worker scans eligible jobs in bounded pages rather than stopping at five jobs
per user, with up to 1,000 evaluations, 10,000 pages, and the existing 50-minute
time budget per cycle. Unfinished results remain pending for the next invocation.
Initial model loading and encoding can take much longer than cached comparisons;
benchmark your PC before choosing a refresh interval.

Preview without external requests:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.watch_hosted_jobs
```

Start the unified worker using private configuration:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.start_hosted_worker
```

One local process owns independent fetching and scoring/email loops. The default deterministic provider uses these concurrent loops too: scoring reads the existing queue immediately, and each accepted job snapshot wakes it without waiting for the remaining company fetches. Company downloads run with at most four concurrent requests and four buffered company results; snapshot writes remain serialized. One-shot and fetch-only commands use the same bounded parallel downloads. Shutdown cancels pending downloads and waits for in-flight requests to finish within their existing source timeouts. Inactive and discovery-only catalog records are excluded; blocked or unverified sources require verification before activation. Fetches target
five-minute intervals measured from their start; an overrun finishes before the
next fetch starts, without overlapping fetches. Scoring continues while boards
are downloaded. Successful snapshots enter the hosted pending queue immediately;
partial board failures are logged and retain previous data without blocking scoring.
If a pass reaches its 50-minute budget, the local worker saves its last attempted
company ID in ignored `data/hosted_fetch_cursor.json` and resumes after it on the
next pass. The cursor resets after all listed companies have been attempted.
The deterministic scoring loop evaluates up to two candidates concurrently per
account batch using separate SQLite cache connections. Hosted score writes remain
serialized, and the shared local embedding model keeps its existing encode lock.
The optional Groq scoring provider remains sequential to preserve its shared
key and quota state.
Complete fetch failure or exhausted budgets stop that loop for review.
Transient timeouts, connection failures, and HTTP 502/503/504 on the read-only
hosted `companies` and `work` endpoints get at most three attempts, waiting 30
then 60 seconds without holding the write lock; shutdown interrupts these waits.
Authentication, TLS, rate-limit, invalid-response, and other endpoint failures
are not retried. No Groq request or hosted POST is replayed by this recovery.
If email delivery fails or its response is uncertain, this process pauses further
email checks and logs the need to reconcile provider/sent history, while
deterministic scoring continues. The process still reports a failed status when it eventually
exits. Reconcile email state before restarting delivery; a process restart does
not clear the existing hosted email pause marker. Scoring exceptions, failed
batches, and client initialization or cleanup errors trigger a new scoring
connection after 30 seconds. Each batch reads the persisted queue again rather
than replaying the failed request. Recovery preserves the email pause state;
shutdown interrupts the delay. Persistent configuration or provider errors still
need correction, and recovery requires the worker process to remain running.

When no saved role-family profile exists, Groq generates and saves 5–7
resume-supported role families with equivalent title aliases. The default worker
uses deterministic local scoring after this title gate; the prior full JD/resume
Groq scoring remains an explicit provider choice. Profiles are reused until
resume/model/profile changes. The local embedding model is required by the default
worker. A batch processes up to five candidates per account; remaining eligible
work persists for later batches.
After a successful scoring batch, qualifying unsent matches are emailed immediately
using each account's saved minimum fit score. Off preferences, subscriptions,
stale-result checks, sent-history deduplication and uncertain-email pause protection
remain enforced. No resume rewriting, applications, or no-match reminders run.

Jobs, profiles, scores and email history stay in the hosted database. The PC must
remain awake and online. Configure GROQ_API_KEY only when a missing role-family
profile needs generation; saved/custom profiles and deterministic scores need no
Groq key. Optional Groq key slots remain available for the explicit legacy provider.
Credentials are never displayed. The sign-in installer uses the same
launcher and refuses to overwrite an existing task:

```powershell
.\scripts\install_worker_startup.ps1 -WhatIf
.\scripts\install_worker_startup.ps1 -Confirm:$false
```

Explicit legacy local similarity commands and previously saved rankings remain
available, but should not run alongside this scheduler. Stop an old worker before
starting the unified launcher; inspect uncertain email attempts before any restart.

### Retired daily cloud automation

The separate GitHub fetching, scoring and email schedules have been removed.
`.github/workflows/daily-automation.yml` now provides manual offline validation
only. Deployments still use the existing deployment workflow. The local unified
worker is the sole live automation scheduler; the website retains authentication,
CSRF protection for browser requests, and separate authenticated worker endpoints.

When needed, the worker generates **5-7 distinct best-suited role families**
from each resume, ranked by suitability and supported by actual resume-line
references. Each family contains equivalent job-title aliases, so Software
Engineer, Software Developer, SDE and SWE occupy **one family slot**. Groq proposes
3-8 aliases per family; validation allows at most 20. Known software, backend,
frontend, fullstack and QA aliases expand matching without using additional family
slots. Groq can supply additional employer wording without code changes.
Duplicate family names and equivalent aliases shared across families are rejected.
Suggestions use the configured Groq model and existing ordered key pool after
redacting direct identifiers. They are
saved privately in `resume_role_titles` and reused across runs; a changed resume,
profile version, or Groq model requires regeneration. If the resume cannot
support five distinct families, an explicit `insufficient_evidence` result is
saved with no families; the worker does not pad the list with synonyms or score
every job. The `resume-families-v2` version invalidates old literal-title profiles
and requests regeneration on the next eligible worker run. The existing
`resume_role_titles` table is reused; no additional migration is required.

After existing preference, subscription, and senior-title filters, the worker
compares **job titles only** against each family's aliases before loading full
descriptions or evaluating JDs. Matching ignores word order, punctuation, and
junior/graduate/internship markers, and normalizes explicit aliases such as
SWE/SDE, developer/engineer, back-end/backend, and Eng./Engr/Engineer. A recognized role may
have additional team, technology, product or location words: `Software Engineer -
Payments`, `Backend Developer Python`, and `Application Programmer - London` can
reach full-JD scoring. Known technology prefixes such as `Python Backend Developer`
are accepted, and versions attached to known technologies (`Python 3.12`, `Python3`)
are not treated as employer levels. The technology vocabulary comes from the
existing skill catalog. Exact matches take precedence; otherwise the most specific
recognized role selects the family. The `Associate` prefix is ignored
for this family gate, including saved aliases: `Associate Python Developer` can
match Python Development. This does not establish experience eligibility; Groq
checks the full description. Explicit Associate, junior and internship preferences
accept equivalent role titles but still require their qualifier. For example,
Associate Python Developer can match Associate Python Engineer, but not Python Engineer.
Unmatched numeric/Roman levels,
senior/management suffixes and unrelated leading specializations remain held:
`Security Software Engineer 5` cannot pass a suggestion of `Software Engineer`.
Employer levels remain specific to the saved alias; `II`, `IC2` and `2` are not
assumed equivalent. Combined distinct roles such as `Software Engineer / Data Analyst`
are held rather than selecting the first role; equivalent combined titles such as
`Software Engineer / Software Developer` remain eligible. Seniority checks use
whole words/phrases, so staffing, managerial and leadership are not mistaken for
staff, manager or lead. Actual senior, manager, staff and lead roles remain excluded.
Groq supplies semantic variants during family generation; runtime matching uses
those aliases and known equivalents, not an embedding-similarity cutoff. Unseen
wording can still remain unmatched. A family match does not establish experience
eligibility; the complete-JD evaluation remains necessary. Unmatched jobs remain
stored. Broad role preferences also recognize known equivalent titles and family
labels such as `Software Engineering`; explicit level/internship preferences are
not broadened by this recognition. Explicit role preferences are expanded only
within a matching family in a query copy, so selecting Software Engineer also
allows Software Developer.
Other selected families are not implicitly enabled. Explicit qualifier and level
requirements remain enforced, and location/employment/stipend/subscription filters
continue to apply. Saved preferences are never overwritten. Until a profile exists,
the worker checks other filters to discover pending work but returns no scoreable
jobs; role filtering is applied with aliases once the profile has been generated.

The worker orders title matches by family order, then ascending job ID, and
selects up to **five missing/stale evaluations per account per batch**. The
default provider scores these jobs with the deterministic local engine and saves
the component breakdown. The explicit `--provider groq` path retains complete-JD
Groq evaluation. Resolved career-posting titles are
checked again before evaluation, and the server rechecks titles before saving
scores. Title generation shares the 100-operation cycle budget with JD evaluation;
429 key rotation remains subject to the existing key-pool limits. Suggestions are
generated only when an account has otherwise eligible pending jobs. Existing scores
are retained. The separate offline similarity worker and manual local Groq commands
retain their scoring providers and do not use the hosted family gate. Their shared
role-preference filter also recognizes equivalent broad role names.

Apply additive migration `018_resume_role_titles.sql` and `031_deterministic_breakdown.sql`
after a verified database backup, then reload the website and restart the hosted
deterministic worker together. The
updated `/internal/worker/work` response can request a title profile, which the
worker saves through the authenticated `/internal/worker/role-titles` endpoint.
Old workers cannot process that new request. No website request calls Groq to
generate titles. No new dependency is required.
Its own 50-minute matching, 20-minute evening
fetch and 7-minute email budgets leave room within the job limits. The evening
fetch needs neither Groq nor Gmail credentials on GitHub. Reaching a limit reports
failure and defers unfinished work to another scheduled run. Transfers are limited to 2 MB;
oversized snapshots/batches fail explicitly without replacing stored snapshots.
Up to 1,000 companies/accounts and 5,000 jobs per snapshot are supported.
Failed boards retain previous jobs and are skipped for scoring.
Invalid evaluations and scoring HTTP 400/413/422 rejections defer that candidate
and continue with the remaining candidates. Cloud matching uses Groq only.
Each batch starts with the first available key, beginning with `GROQ_API_KEY`
(Key 1). Keys with an observed provider cooldown are skipped. HTTP 429 advances
to `GROQ_API_KEY_2` (Key 2), then `GROQ_API_KEY_3` (Key 3),
`GROQ_API_KEY_4` (Key 4), `GROQ_API_KEY_5` (Key 5), `GROQ_API_KEY_6` (Key 6),
and `GROQ_API_KEY_7` (Key 7); blank optional slots are skipped and duplicate
configured keys fail before network calls. The same
candidate is evaluated with the next configured key, which remains selected
for later candidates. Each configured key is attempted at most once per candidate.
No automatic key switch or retry occurs for authentication, timeouts, network
errors or HTTP 5xx. Gemini is no longer read or called, even if its old secret remains.
The complete resume/JD, rubric and evidence validation remain unchanged.
Groq retains its 30-second timeout. Every key attempt requires more than 240 seconds
remaining for status reports, evaluation, hosted save and headroom. Network timeouts
are inactivity limits, not guaranteed total durations. A recovered 429 alone does
not fail the run. Exhausted keys, authentication, network,
other HTTP failures, and hosted description/save failures stop the batch;
uncertain writes are not retried. Completed scores are retained. Any failure
still returns exit code 1. Logs include safe user/job IDs, operation stage and
HTTP status, without response bodies or credentials; the completed scoring
summary includes saved and failed candidate counts.
Later matching runs skip jobs with a current saved score for that user, including
after an interrupted run. Scores marked stale after resume or posting changes
remain eligible for rescoring. Fetching reserves the final two minutes of its
budget, leaving an 18-minute evening fetching window.
The worker records seven Groq key slot statuses per matching run, including which
keys hit HTTP 429 and whether work completed or was deferred. The workflow monitor
shows a single Scored today (IST) total per key, combining completed, validated
evaluations reported across all batches since midnight IST. Positive changes to
batch counts are recorded atomically with history revisions, so repeated reports
do not count twice and reports across midnight belong to their respective days.
These are evaluations, including repeats, rather than unique jobs or confirmed
saved scores. Failed attempts and title suggestions are excluded. The calendar day
is separate from Groq's quota reset window. History is not included in email.
Back up before applying migration `023_groq_daily_scores.sql` using the documented
migration command. Daily tracking begins after migration and server update;
older batch history is preserved but is not backfilled into daily totals.
History is retained without automatic deletion and grows by seven small rows per run.
Statuses describe observed evaluations, not live quotas or predicted reset times.
Provider `Retry-After` (seconds or HTTP date), or a parsed retry duration in a
quota rejection, sets a per-key cooldown shared across queue batches and scoring
client reconnects. When all configured keys are cooling down, scoring waits
interruptibly until the earliest cooldown expires;
the single fetch loop continues independently. Cooldowns are held in memory and
are lost on process restart. Missing usable retry hints retain the existing
30-second reconnect behavior. Uncertain writes and email sends are not retried.
The monitor retains only allowlisted quota dimensions, numeric limit/used/requested
values and timestamps; provider messages and organization details are not stored.
General header capacity may differ from the specific rejected quota. A request
larger than that quota is explicitly identified: waiting alone cannot make it fit.
The model, complete resume/JD and output validation remain unchanged; no automatic
shortening is performed. Deploy the updated hosted API before the updated worker
so the new diagnostic fields and three-, five-, and seven-slot reports are accepted.
Back up the hosted database before applying migration `022_five_groq_keys.sql` through
`.\.venv\Scripts\python.exe -B -m backend.migrate`. It preserves existing history
IDs, evaluation counts and quota metadata while widening slot constraints to five.
Then apply migration `030_seven_groq_keys.sql`, which preserves five-slot history,
quota metadata and daily totals while widening the constraints to seven. Each run's
slot count must remain fixed. Deploy and migrate the server before restarting the
seven-key worker. Configure the additional keys privately as `GROQ_API_KEY_6` and
`GROQ_API_KEY_7`; blank values leave those slots unused.
Key labels identify slots, not accounts; replacing a secret does not relabel old runs.
Interrupted runs remain marked unfinished with their last acknowledged key states.
No key values, fragments, hashes, account identities or provider response bodies are
stored. The worker publishes revisioned snapshots through its authenticated
`groq-status` endpoint with 10-second connect/20-second read timeouts. Invalid,
out-of-order or terminal-state changes are rejected; identical revisions are
idempotent. Status-write failures stop matching without retrying uncertain writes.
To diagnose a slow status acknowledgement, compare the local
`Groq status acknowledgement failed` record with hosted `Groq status timing`
records for the same run ID and revision. Hosted records time connection setup,
file-lock acquisition, transaction start, saving, and commit; elapsed seconds are
cumulative from handler entry. A long access-log duration with a late handler-entry
record points to delay before the handler. Local failures record exception/cause
types, HTTP status when available, and elapsed seconds, without private error text.
These diagnostics do not change timeouts, retry writes, or restart stopped workers.
The additive `008_groq_key_history.sql` migration creates only history storage;
if its table is absent, the admin panel explicitly reports that the database update
is needed and logs the missing migration; saved dashboard analytics still load.
Existing jobs, users and scores are retained. Before the next matching run, deploy
the hosted endpoint and migration using the backup-producing offline import below,
then reload the web app. Do not edit applied migrations. An older runner still
works with the migrated host; the new runner requires the new endpoint. To roll
back application code, leave the additive history table in place to retain history.
Scoring candidate batches exclude failed boards
before the per-account limit, so retained jobs cannot crowd out refreshed boards.
The runner supplies successful company IDs through the optional `company_id`
query parameters on the internal work endpoint; omitted parameters preserve its
existing selection behavior. Deploy the hosted endpoint before the updated runner.
Email selection requires jobs refreshed on the current India date, current scores, saved minimum
scores, subscriptions and unsent-job eligibility. Email time is fixed at 08:00
India time; weekly cadence and Off remain honored. Saved local send-time/timezone
values are retained for local commands. The Settings page explains the fixed
cloud schedule when configured. No qualifying matches means no email.

Writes share `pipeline.lock` with CLI cycles. Input fingerprints and current
account/subscription checks reject evaluations made stale by edits. When the
worker key is configured, web requests no longer start the local matching thread;
new work waits for the daily GitHub run. Configure only one automation scheduler.
Email requests handle one account each with the existing SMTP/send-log protection.
Gmail acceptance is not proof of inbox delivery. Timeout, interruption, or uncertain
SMTP acceptance leaves `data/email_schedule.paused`; inspect Gmail Sent, bounce
messages, hosted logs and `sent_log` before reconciling and clearing the marker.
Never blindly rerun uncertain sends. Matching still runs when emails are paused.

### Additional target companies

The catalog adds ICICI Bank, Wipro, IDFC FIRST Bank, Futures First, Publicis
Sapient, JioHotstar (through JioStar), DP World, Bank of America, JPMorgan Chase,
Morgan Stanley, Apollo.io, Barclays, Nomura, Arcesium, Cvent and ZS, without duplicate entries.
Apollo.io and Arcesium use their verified Greenhouse boards. The enterprise
connectors use allowlisted official public sources; they do not guess ATS slugs.
`005_career_sources.sql` adds a nullable source selector and unique index. The
existing required ATS fields are compatibility metadata when that selector is
present, and are ignored by fetching and displayed as "Official career site".
Company IDs, subscriptions, users, jobs and scores are retained.

Postman now uses its official Workday board. The import updates the existing
Postman company's source in place, preserving its ID and subscriptions.
`006_extended_career_sources.sql` extends the allowed sources without modifying
migration 005: its original column and unique index are retained as legacy
metadata, and the current column has the extended validation and unique index.
Cvent and ZS use their official public iCIMS listing and description feeds.
The catalog also includes Salesforce, Adobe and Slack through their official
Workday boards, Spotify through Lever, Figma/Asana/Dropbox through Greenhouse,
Airbnb through Greenhouse and Notion through Ashby. Slack uses its dedicated
Salesforce-hosted board. These feeds cover worldwide listings; saved location
preferences still apply. Airbnb and Notion apply the existing senior-title
exclusion before transfer, preserving full descriptions and complete-feed
snapshot semantics within the current hosted limits. Zoom's official career
pages returned HTTP 403 and its catalog entry remains disabled; no access
controls are bypassed. Live checks verified listings, transfer size and full
descriptions for the nine enabled companies on 2026-10-21.
Migration `009_saas_company_sources.sql` extends the source allowlist additively,
preserving existing company IDs, subscriptions, jobs and users. Use the
backup-producing offline company import below before reloading the app.

The catalog also includes PwC, Google, Amazon (India), Apple (India), Netflix,
Microsoft and Meta. Cvent's existing entry and subscriptions are reused.
`007_major_company_sources.sql` extends source validation additively, retaining
the previous source column/index and existing company IDs, jobs and subscriptions.
Run the backup-producing offline import below before reloading the updated app;
the code change alone does not update an existing database.

PwC uses its worldwide Workday experienced-careers board; Google uses its
worldwide public career result/detail pages. Amazon uses its official India
search feed and retains the full description, basic and preferred qualifications.
Apple uses its India listings and full detail data, including both qualification
sections. Netflix uses its worldwide public Eightfold listings and structured
job descriptions; the board can include Netflix-affiliated businesses.
Apple's retail/corporate category is not treated as an employment type.
Google and Apple do not currently expose a verified employment-type field here.
These sources use additive observations, existing limits and senior-title filters.
Live verification exercised pagination, transfer-size checks and one full
description for each adapter. PwC returned a malformed later page; Amazon's
advertised count changed during collection; Netflix repeated some paginated IDs.
Validated observations were retained with warnings under the existing ingestion
policy; these checks do not establish complete, stable worldwide snapshots.

Microsoft's public `/api/pcsx/search` listing protocol and structured full job
descriptions passed live verification. Microsoft is enabled for the existing
additive observation policy: rate limits or changing listing counts retain only
validated jobs, report incomplete coverage, and never close unseen jobs.
Circle's official career site moved to `careers.circle.com`; its `/us/en`
paginated listings and full descriptions use the existing Phenom connector.
Meta's officially published `/jobsearch/sitemap.xml` links to canonical job pages
with structured employer identity, responsibilities, and qualifications. These
full sections are retained together. Its large inventory uses the existing
bounded additive recovery policy, reporting incomplete coverage if a pass stops
before reading every page; unseen jobs are never closed.
Paradox's official careers link redirects to Workday. Its connector is limited
to the official Paradox search and rejects descriptions that do not name Paradox;
unrelated Workday roles are not fetched through this company record.
All six sources are registered for activation through the existing verified-
catalog sync, preserving company IDs and subscriptions. Clutch's saved career
URL returns 404 and its published sitemap contains no careers feed.
No access checks,
rate limits, or full-description validation are bypassed.

Target companies offers case-insensitive name search. Disabled companies are
visible only to admins in Settings and dashboard subscriptions; regular users see
active companies only. Disabled companies cannot be subscribed to, including by
admins.
It initially shows 12 entries; **View more** reveals 12 more at a time, and
**View fewer** collapses the list. Searching and collapsing preserve checkbox
selections, including selections outside the visible results. Without JavaScript,
all companies permitted for the signed-in account remain visible. Picker checks: `node tests/test_company_picker.cjs`.
Lever snapshots omit duplicate HTML fields only when usable plain versions
exist; complete descriptions, requirement lists and employment metadata remain.
This brings the verified Paytm snapshot below the existing 2 MiB transfer limit.

ICICI's anonymous featured-job feed is decoded with the public client's AES-GCM
response format, using cryptography and an in-memory transport key read from its
verified client. No JavaScript is executed and no authentication credentials are
used. Both standard and encoded custom descriptions are preserved as readable
text; deleted postings are excluded. Featured jobs are partial observations,
never a complete inventory or evidence for closing unseen jobs.
Futures First uses its official paginated listing feed and full descriptions
from `futuresfirst.com/job-details/`, identifying requests as StudentConnect.
Both sources are enabled through the existing catalog sync, preserving company
IDs and subscriptions. Clutch remains unavailable until an official feed is verified.
Morgan Stanley's connector covers its public student/graduate feed; Nomura's
connector covers its official India listings. JioHotstar uses the shared JioStar
career board, which includes roles for other JioStar businesses. Other new feeds
currently cover worldwide listings; saved user location preferences still apply.

Enterprise listing snapshots apply the existing senior-title exclusion before
transfer. Full descriptions are loaded for eligible scoring candidates and
validated/stored through the authenticated worker before evaluating. Description
failures never become fabricated summaries. Saved descriptions are retained while
listing metadata is unchanged; a description-only edit that does not change that
metadata is not detected by the listing fetch. Employment-type preferences still
require structured source data; leave those filters empty for sources without it.

Full live checks passed for Postman, Cvent, ZS, JioStar, Publicis Sapient, DP World,
IDFC FIRST Bank, Bank of America, Morgan Stanley, Barclays and Nomura during
development. Wipro and JPMorgan passed new live listing, transfer-size and
full-description checks using the existing additive observation policy. Wipro
returned 1,671 eligible jobs; JPMorgan returned 205. Both runs retained incomplete
observations because listing counts changed, and Wipro repeated IDs. These are
validated observations, not complete worldwide snapshots. Both sources are now
enabled on import, including existing inactive catalog rows; other companies'
activation choices are preserved. A source failure retains prior jobs and is
not reported as a successful empty board. Run the backed-up offline company
import described below and reload the app to apply activation to a hosted catalog.

Paginated career feeds use additive observations rather than complete snapshots.
Validated pages collected before a timeout or pagination failure are retained with
a warning; a failure before any validated page still fails the fetch. Identical
IDs are collapsed, and conflicting IDs are withheld for that run. Missing jobs
and empty observations never close stored jobs. Only new, changed or reactivated
observations enqueue matching. The server derives this policy from company
configuration and rejects conflicting worker modes. Cloud observations are split
within the existing job-count and 2 MiB transfer limits; accepted batches remain
saved if a later transfer fails. Batching happens after collection and deduplication,
so a process crash during collection cannot save those pages.

Greenhouse, Lever, Ashby, Morgan Stanley and Publicis Sapient retain complete-feed
snapshot behavior, including closure on successful empty results. Wipro uses the
site's date sort. Paginated sources can retain closed jobs until closure is confirmed
independently; absence from a crawl is not proof of closure. Automatic detail-page
closure is deferred until removed-job responses are verified. Existing activation
choices are preserved except for the requested Wipro/JPMorgan activation on import.

The 6:30 AM / 6:30 PM fetch and 8:00 AM email schedules,
runner-minute caps, authentication and email safeguards are unchanged. Large
worldwide feeds may not finish within the evening budget and wait for the morning
cycle; two scheduled fetch runs do not guarantee two complete refreshes of every
board. The 1,860-minute scheduled maximum excludes reruns and other workflows.

After publishing the reviewed changes and pulling them into PythonAnywhere, run
the offline import **before reloading the web app**:

```bash
cd ~/StudentConnect
python -B -m scripts.seed_companies
```

Use the same Python environment as the hosted app. This command creates a new,
uniquely named SQLite backup, checks it, applies migrations, and imports the
catalog without calling any career site, Groq, or email service. Existing backups
are not overwritten. Check that the import succeeded, reload the PythonAnywhere
web app, then select available companies in Settings and save.

For an explicitly authorized **read-only live** source check on a machine with
network access, run `python -B -m scripts.check_career_sources hotstar dpworld`
(or supply other registry keys from `backend/career_sources.py`). This checks
complete snapshots, transfer size, and one description; it does not write SQLite
or call Groq/email. Offline tests never run this command or contact real services.

Activation (no paid PythonAnywhere task is needed; apply catalog migrations first):

1. Review and publish this code to the GitHub repository's default branch, then
   deploy the same source to the existing PythonAnywhere checkout. Do not replace
   its `.env`, database, uploads, or backups. The workflow is schedule-only.
2. In the hosted private `.env`, add a separate `STUDENTCONNECT_WORKER_KEY`:
   64 random hexadecimal characters. Generate it into that file without printing
   it, using the hosted Bash console from the project directory:

   ```bash
   .venv/bin/python -c 'from dotenv import set_key; import secrets; set_key(".env", "STUDENTCONNECT_WORKER_KEY", secrets.token_hex(32))'
   chmod 600 .env
   ```

   Generate once; rotation requires updating the GitHub secret too. Keep the
   existing Gmail settings, signing key and HTTPS site origin. Reload the Web app
   and keep Force HTTPS enabled. Ensure company boards are already seeded using
   the documented setup; the cloud worker reads existing active boards.
3. In GitHub **Settings → Secrets and variables → Actions**, add repository
   secrets `STUDENTCONNECT_WORKER_KEY` (same private value) and `GROQ_API_KEY`.
   Add optional secrets `GROQ_API_KEY_2` through `GROQ_API_KEY_7` for the six ordered
   fallback slots. Save actual keys only through GitHub's private secret interface,
   never in source, logs or chat. The worker no longer references the Gemini secret
   or its model variables. Optional keys belong only on GitHub for cloud matching;
   PythonAnywhere needs the worker credential but not these Groq secrets. Local
   scoring commands continue using only the primary Groq key.
   Copy the worker key through the private provider interfaces only; never paste
   it into chat, source, logs, screenshots or workflow YAML. Add repository variable
   `STUDENTCONNECT_BASE_URL=https://gauravchhajer.pythonanywhere.com` (adjust only
   if your deployed hostname differs). The matching workflow uses the documented
   default Groq model/context; update both together if changing models.
4. Enable Actions, set the spending stop, and enable workflow failure notifications.
   Check all three runs daily initially. Confirm fetched postings, scores, Gmail Sent
   and hosted send records after the next scheduled morning runs. Actual provider
   connectivity and inbox delivery must be verified after activation.

The 1,860-minute cap covers this schedule, not all account activity. Quotas,
provider outages, hosted storage/CPU limits, web-app expiry and GitHub scheduling
can interrupt service. Keep private backups and monitor the PythonAnywhere app.

## Verification

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -m pip check
node tests/test_constellation.cjs
```

Tests use temporary databases and mock HTTP calls. No formatter, linter, or type
checker is currently configured. `pip check` checks dependency consistency,
not known vulnerabilities.

## PythonAnywhere invited beta

Target: `https://gauravchhajer.pythonanywhere.com/`. These steps prepare an invited
beta, not an always-running job pipeline. Do not publish credentials or private
data to GitHub. Windows environment variables do not transfer to the server.

1. Push reviewed source changes yourself, then open a PythonAnywhere Bash console:

   ```bash
   git clone https://github.com/gaurav-chhajer/StudentConnect.git
   cd StudentConnect
   python3.12 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```

   If already cloned, review local changes before updating; do not overwrite them.
   Confirm your absolute project path using `pwd`.

2. Decide whether to start fresh or retain local data. For retention, stop local
   writers, take a SQLite backup, and upload that backup as `data/jobs.db` plus
   `data/uploads/` through your private PythonAnywhere Files interface. Preserve
   upload filenames and existing accounts. Never overwrite a populated hosted
   database. For a fresh installation, the migration creates the database:

   ```bash
   .venv/bin/python -B -m backend.migrate
   ```

   Back up any existing database before running migrations.

3. Create a private root `.env` using `.env.example` as the template. Set
   `STUDENTCONNECT_BASE_URL=https://gauravchhajer.pythonanywhere.com`, your existing
   Groq settings, `DIGEST_FROM_EMAIL=improvingjobsearch@gmail.com`, and the Gmail
   app password. Set `STUDENTCONNECT_SECRET_KEY` once to a random 64-character
   hexadecimal value. Generate it directly into the private file without printing:

   ```bash
   .venv/bin/python -c 'from dotenv import set_key; import secrets; set_key(".env", "STUDENTCONNECT_SECRET_KEY", secrets.token_hex(32))'
   chmod 600 .env
   ```

   Run the generation command only during initial setup: replacing the key logs
   everyone out. Existing process variables take precedence over `.env` values.
   WSGI rejects missing hosted settings or email credentials before serving.

4. In the **Web** tab, select manual configuration and Python 3.12. Set the virtual
   environment to the absolute `.venv` path. Replace the provider WSGI file with
   the following, correcting the project path to match `pwd`:

   ```python
   import sys
   sys.path.insert(0, "/home/GauravChhajer/StudentConnect")
   from wsgi import application
   ```

   Console-free release activation automatically logs a cleanup preview and removes
   obsolete revision directories before extraction, under the pipeline lock. It keeps
   the active revision and any pending revision. Successful activation therefore
   leaves the new active revision and its immediate predecessor for rollback;
   the next deployment removes older inactive code before extracting its replacement.
   Staging directories, database backups, resumes, and shared data are
   preserved. Cleanup errors stop activation; no cleanup runs without an established
   active revision. This policy takes effect when the updated release loader is deployed.

   Enable **Force HTTPS before Reload or inviting testers**. HTTPS redirection is
   handled by PythonAnywhere; the app uses secure cookies and accepts only the
   configured hostname. Do not map the repository, `.env`, `data/`, or uploads as
   public static directories. Flask already serves `frontend/static/`.

5. If there is no owner account or pending owner invitation, explicitly send the
   first invitation from the console:

   ```bash
   .venv/bin/python -m dotenv -f .env run --no-override -- .venv/bin/python -B -m scripts.invite_owner
   ```

   This prompts for confirmation and sends a real email. Use the existing profile
   email to retain its data. Register using the emailed code, then invite testers
   from the owner's Invitations page. Each tester chooses their own companies and
   uploads their own resume. Recovery emails include the hosted reset page URL.

Verify HTTPS redirection, sign-in after a Web Reload, registration, password
recovery, and isolation between two test accounts. Actual hosted Gmail and Groq
connectivity still need testing. Free-tier outbound allowlists can block boards
(especially Ashby), and new free accounts lack scheduled tasks. Run fetch, score,
and email commands manually with the same dotenv prefix; preview email before
adding `--send`. Web requests do not automatically fetch or score jobs. Arrange
private backups and monitor storage limits and web-app expiry.

Official setup: [Flask WSGI](https://help.pythonanywhere.com/pages/Flask/) and
[Force HTTPS](https://help.pythonanywhere.com/pages/ForcingHTTPS/).

### Optional free Netlify address

Keep `STUDENTCONNECT_BASE_URL` pointed at PythonAnywhere. Register both
`https://gauravchhajer.pythonanywhere.com/auth/google/callback` and
`https://jobspresso.netlify.app/auth/google/callback` on the Google Web OAuth client.
Generate a separate 64-character lowercase hexadecimal secret with
`secrets.token_hex(32)`. Store the same value as
`STUDENTCONNECT_NETLIFY_PROXY_SECRET` in the private PythonAnywhere `.env` and
the free Jobspresso Netlify project's environment variables. If Netlify offers
environment variable scopes, include Runtime.

Release the Flask change through the existing PythonAnywhere workflow, then
deploy only the `netlify-proxy/` configuration to the Jobspresso Netlify project.
The signed production proxy selects the Netlify Google callback. Direct visits
continue to use the PythonAnywhere callback. Check sign-in and sign-out on both
addresses before sharing the Netlify URL.

## Automatic PythonAnywhere deployment from main

Map `/static/` to the hosted repository's `public-static` directory in the
PythonAnywhere Web tab. The release loader updates this link on activation so
the host serves assets from the same release as the web application.
The hosted release archive omits the offline ESCO review catalog. Its source
file remains available in repository checkouts for taxonomy review.

Deploy only through **Actions > Deploy PythonAnywhere**, or by publishing a
reviewed commit to `main`. The workflow tests the exact commit before deployment;
the deployment CLI refuses to run outside GitHub Actions. Direct deployments
from a developer PC are not the release process.

The workflow uses the PythonAnywhere Files API and an existing private Bash
console. It briefly disables the web app, takes the pipeline lock, reclaims
obsolete code while preserving the active release, and extracts a checksum-verified
archive. Shared `data/`, `.env`, existing backups and resumes are preserved.
Before pending migrations, it holds an exclusive SQLite lock, downloads a
consistent snapshot to the ephemeral Actions runner, verifies its size, SHA-256,
SQLite integrity and migration history, and uploads it to the approved private
Google Drive backup folder:
`https://drive.google.com/drive/folders/1hEjfbohN59bQ0NJcC87VV_CSC0P6hmTK`.

Drive's stored byte count, SHA-256, parent folder and non-trashed state must
match before the runner acknowledges the backup through the console. The SQLite
lock remains held from snapshot creation through migration, so a stale backup
cannot authorize a newer database. Public or domain-wide destination-folder
permissions are rejected. Backups are never published as GitHub artifacts or
committed to the repository; the runner copy is temporary. Existing Drive backups
are retained, never replaced or deleted. Google OAuth credentials remain in GitHub
Actions secrets and are never copied to PythonAnywhere.

After migrations and isolated startup checks pass, the console removes only the
verified temporary release ZIP to make room for activation metadata. The runner
publishes the exact commit/run request, re-enables and reloads the app, and requires
a successful matching deployment status and active revision. The current active
code remains available for rollback if preparation fails. Backups are required
only when migrations are pending; ordinary code releases do not copy the database.
When the geography reference is unchanged, the deployment verifies the active
file's SHA-256 and links it into the new release. A changed reference is included
in the release archive.
If hosting disk quota is exhausted, reclaim only explicitly approved archived
code before retrying. A partial `.releases/<commit>.staging` directory is retained
for inspection and blocks reuse of that commit's extraction directory. Preserve
it and deploy a fresh reviewed commit, or obtain approval for scoped staging
cleanup. Never include shared `data` or `.env` links in archived-code cleanup.
An unexpected failure during the final in-process import requires a new reload
after the cause is fixed. Application data and credentials remain
in `/home/GauravChhajer/StudentConnect`.
The migration and startup checks run with that checkout's `.venv/bin/python`,
because the WSGI process itself runs under uWSGI.

Configure these repository **Actions secrets** before enabling the deployment:

- `PYTHONANYWHERE_API_TOKEN`: the existing hosting API credential.
- `GOOGLE_DRIVE_CLIENT_ID`, `GOOGLE_DRIVE_CLIENT_SECRET`, and
  `GOOGLE_DRIVE_REFRESH_TOKEN`: a user-authorized Google OAuth application with
  Drive API access to the approved folder. These are automation credentials;
  connecting Google Drive to ChatGPT does not configure Actions authentication.

Set the repository **Actions variable** `PYTHONANYWHERE_CONSOLE_ID` to the existing
running deployment Bash console (currently `49305085`). The folder ID is pinned
to the user-approved destination in the workflow. For this single-account backup,
use Google's Personal mode onboarding at
`https://console.cloud.google.com/auth/overview/personal`. It creates a separate
owner-only project/client without external-app branding verification or the
seven-day Testing-token expiry. Existing External projects cannot be converted
to Personal mode. A verified, published External OAuth application is also
supported. Prefer a `drive.file` grant
with the destination folder explicitly authorized for that application; broader
Drive access is not required by the upload protocol. A service account cannot own
files in personal My Drive; use user OAuth for personal Drive. Folder links alone
do not grant the runner access. No API call changes folder sharing.

For the selected-folder bootstrap, open Personal mode onboarding, select Desktop
app, and download the new client's JSON to your computer without committing it.
Enable Drive API and Picker API in that new project. The helper requests only
`drive.file`; use the same Google account that created the Personal-mode client.
Create a short-lived fine-grained GitHub token limited to this repository with
Secrets and Variables read/write permissions.

Install the setup-only dependency with the repository-local Python:
`python -m pip install -r requirements-setup.txt`. Then run
`python -B -m scripts.setup_drive_backup` from the release checkout. Open the
printed loopback URL on this computer. Select the client JSON and enter the GitHub
token only in the local password field. Google opens its own consent and Picker
flow, restricted to the approved folder. The helper checks OAuth state, PKCE,
scope, exact selected folder, write access and non-public sharing before offering
a separate Save confirmation. The three credentials are encrypted with GitHub's
repository public key and sent directly to Actions Secrets; they are never
printed, saved as local credential files or sent through chat. An existing
different console variable is not overwritten. The helper binds only to
`127.0.0.1`, validates Host/Origin/session/CSRF, omits URL logging and expires after
20 minutes. Setup dependencies are installed in CI for these tests, not on the
PythonAnywhere web app. No source commit or deployment occurs during bootstrap.

The existing PythonAnywhere web app must continue to import `from wsgi import application` from that project
directory, and its virtual environment must already contain `requirements.txt`.
The workflow compares the hosted requirements file with the tested commit and stops
if they differ; dependency installation still requires a separate reviewed step.
The workflow uploads the tested loader and WSGI entry point after preserving
their previous contents, so the old checkout need not be pulled manually.

The workflow shares the scheduled worker concurrency group. It waits up to four
minutes for `data/deployment-status.json` to report the exact run and commit. A
failed upload or rejected reload stops without retrying mutations. If the reload
response is lost to a network error, the runner checks status within that same
four-minute window without resending the reload. Only a successful status for
the exact run and commit confirms activation; stale, missing, or failed status
cannot produce success. Off-host preparation has a 15-minute hosted deadline;
the runner allows 850 seconds for preparation and four minutes for activation.
The workflow has a 30-minute job budget including its full test suite. Transfer
and API failures stop without automatically retrying mutations. Cleanup interrupts
the waiting console and restores the web app when preparation fails; if hosting
cannot acknowledge recovery, inspect and restore the app in its dashboard before
retrying. Backup integrity checks and retention of the previous release still
gate activation. Safe exception and cause types distinguish connection
failures from timeouts without exposing private error text. Check the status file,
the website, and the PythonAnywhere error log before retrying an unresolved timeout. Releases
are retained for rollback and use the free account's disk allowance; remove old
releases only after a separate backup and review. Private `data/boards` in the
existing checkout remains the board source for the web app.
The verified migration helper is loaded from the release archive, so the older
host checkout does not need a console update. If a release causes a startup error,
`scripts.restore_pythonanywhere_wsgi` remains available as an emergency recovery
command in GitHub Actions after switching the workflow step for a reviewed rollback.

## Personal local application worker

### Admin workflow monitor

To import the thirty verified missing ATS boards on an existing hosted database,
run `.venv/bin/python -B -m scripts.import_missing_boards` from the project
directory after deployment. It takes the pipeline lock, creates a unique private
backup, checks its integrity, and inserts missing boards without replacing
existing company IDs or activation settings. It makes no provider requests and
does not send emails. Restart the updated PC worker to load parallel fetching.

The Matching queue page lists stale scores in pages of 30 with their current
exclusion reason, including inactive jobs, subscriptions, preferences, and
role-family aliases. Excluded historical scores remain stale. The hosted worker
acknowledges empty tasks through an authenticated POST. The eligibility scan runs
before acquiring the write lock; the server then rechecks the task revision,
resume/preferences and role profile under the lock before completing the task.
Concurrent eligibility changes keep the task pending. Deploy the server before restarting the updated
PC worker. Older workers can still score but do not acknowledge empty tasks.
Score saves validate only the submitted posting and retain the pending task;
the next empty-work acknowledgement completes it. They never scan the full
job pool while holding a write transaction or the pipeline lock.
With a current role profile, an acknowledged complete task avoids another full
job scan. New postings, descriptions, resume or preference changes, subscriptions,
verified or re-enabled accounts, role changes, re-enabled companies and reopened
jobs queue matching again. Explicit company-scoped work still checks its jobs.
Posting imports check only their changed active jobs against each subscribed
account's current role profile and preferences before reopening matching. Unrelated
or ineligible postings and manually closed jobs do not restart a full scan.
Accounts without a current role profile still queue bootstrap work; all validated
postings are retained regardless of which accounts currently match them.
Invalid account matching metadata is logged and queues review without rejecting
otherwise valid provider jobs. Posting changes and their queue updates remain atomic.
Read-only feed receipt requests use the worker's bounded network recovery;
uncertain uploads retain their original transfer identity for reconciliation.
Title scans reuse repeated title matches within a bounded request-local cache.
Location normalization skips Unicode combining-mark iteration for ASCII text;
country/city coverage and eligibility rules stay the same. After large catalog
imports or index changes, refresh SQLite planner statistics during a maintenance
pause (`ANALYZE jobs; ANALYZE scores;`). Missing statistics can cause bounded job-ID
queries to probe the company index repeatedly instead of using primary-key lookups.

Netflix listing requests use the official frontend's ordinary-search query with
empty `recommended` and `profile` fields and the published `sort_by=new` order.
Default relevance pages can change advertised counts and repeat job IDs.
Paginated observations are reconciled with the official job sitemap and exact,
boolean open-status responses in batches of 100 IDs. Only explicitly closed IDs
are excluded. Missing active IDs or conflicting observations require validated
official job pages, with at most 100 exact-page recoveries per pass. Final status
responses must remain unchanged, and the active-ID inventory must match both the
final advertised count and its first-page IDs. An unreconciled pass still fails;
Netflix does not use the additive incomplete-coverage policy. Existing request,
page, inventory, response-size, cancellation and deadline limits still apply.

Location matching reads `backend/location_reference.json.gz`, a bounded, offline
projection of the GeoNames reference distributed by geonamescache 3.0.2. It retains
252 countries, 234,908 cities, all 1,418,691 original city names/alternate names,
and 51 US states. The resulting 964,470-alias index is identical to the previous
index. Compressed input is limited to 10 MiB and decoded input to 32 MiB; missing,
corrupt or incompatible data fails explicitly. Attribution and source-license
information are in `backend/location_reference.LICENSE.txt`.

After installing the local development requirements, regenerate this asset with
`.\.venv\Scripts\python.exe -B -m scripts.build_location_reference`. The generator
requires the pinned source version, validates coverage fields and replaces the
generated file atomically. Runtime location matching does not import geonamescache.
Validate the release archive and retain an off-host copy of the original wheel
and requirements before changing server dependencies. Near the hosting quota,
pause the worker, remove the unused package and immediately activate the tested
asset-aware release to provide extraction space. Keep a known asset-aware release
for rollback; older releases require restoring geonamescache 3.0.2 and their
original requirements before activation. A separate dependency-manifest release
then removes the obsolete runtime requirement while retaining local build support.

Administrators have a **Workflow monitor** navigation tab at
`/admin/workflow-monitor`. The route requires an authenticated admin account and
only reads that account's workflows, scoring, application, and email history.
Changing the workflow ID cannot reveal another account's workflow. It does not
start workers, approve jobs, edit credentials, or send applications from the web.

The monitor separates local discovery, local relevance scoring, email delivery,
and the personal application agent. Select a workstream to see saved jobs,
original/final AI fit scores, whether a prepared resume was revised or retained,
confirmed application states, Notion states, and email history. Local relevance
is labelled separately from AI fit. Older materials without a recorded revision
flag say that the revision status was not recorded rather than guessing.
Local job history is limited to the latest 1,000 openings from the account's
configured target companies (or the existing all-companies default); counts
describe that window. Job lists page 20 at a time, and activity pages scan at most
100 events. Severity filtering applies to that event window; older activity is
available separately. Workflow source coverage remains limited by the original
search adapters.

Migration `015_workflow_monitor.sql` adds independent worker events and last-report
tables without changing existing job or application rows. Back up and apply it
with the existing initializer before restarting the workers:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter init --run
```

Restart the website and existing workers to load the updated code. Worker starts
remain explicit; the monitor does not alter Windows startup tasks. New structured
events include fetch results, local scores, sent-digest jobs, fit evaluations,
resume changes, approval waits, and confirmed agent submissions. Old raw text logs
are not imported. Events store allowlisted codes, resource IDs, numeric metrics,
and UTC timestamps; no keys, raw exception messages, resumes, or provider payloads
are exposed. Read-only page polling occurs every 10 seconds, can be paused, and
preserves open details. A failed refresh retains the last snapshot.

Status reports show the last observed stage, not proof a process is alive. Reports
older than 15 minutes are marked stale unless a terminal state was reported.
Scheduled next checks are estimates. Errors use fixed explanations and recovery
steps; unknown causes are explicitly unknown. Monitoring writes follow existing
SQLite transactions and local worker locks. A telemetry database failure is not
silently ignored. These audit tables grow with recorded activity; no automatic
deletion or retention policy is introduced.

### Admin user activity

Administrators can open **Users** at `/admin/users` to see registered account
names and email addresses, active/disabled status, current match counts, and each
account's latest successful sign-in in UTC. Match counts include non-stale scores
for active jobs at active companies and respect a user's selected-company settings.
The list is paginated at 100 accounts per page and is restricted to administrators.

Migration `028_account_last_login.sql` adds the latest-sign-in timestamp. It records
successful password sign-ins and Google sign-ins going forward; earlier sign-ins
cannot be reconstructed and display as not recorded. Back up the database, apply
the normal migration command, and restart the website before using this page.

Monitor checks:

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_workflow_monitor
.\.venv\Scripts\python.exe -B -m unittest tests.monitor_browser_checks
```

### Five-minute Lever agent

The first autonomous submission path is `scripts.run_recruiter_agent`. It uses
the saved workflow, profile, scoring/rewrite checks, application states, and
optional Notion tracker. There are no new dependencies; apply the monitoring
migration above before starting the updated agent. Configure
the process credentials described below and create a workflow with `analyze`
first. Preview is read-only and makes no external calls:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter_agent --workflow-id 1
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter_agent --workflow-id 1 --run
```

`--run` authorizes discovery/scoring, preparation, and actual submission of the
explicitly selected Lever jobs in that workflow. The agent searches an analyzed
workflow once, exports the spreadsheet, and waits for numbered approval. In a
second terminal, inspect the workbook and select only Lever rows, for example:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter approve --workflow-id 1 --numbers 2,5
```

The next check prepares reviewed materials and submits ready selected jobs.
Checks start every 300 seconds, or after the previous check finishes if it took
longer. One process owns the agent lock; each cycle also takes the existing
application lock. Approval remains possible between cycles. `--once --run`
performs one cycle and exits, including when waiting for approval. Ctrl+C stops
the worker; it does not install startup tasks or change the separate local
fetch/similarity/email worker.

Original scores must exceed 60; the final validated document must score at least
80, with 90 as the target for originals scoring 80-89. Existing factuality,
eligibility, freshness, salary, red-flag, answer, and duplicate checks remain in
force. Non-Lever selections stop this agent before preparation. Unknown required
answers and other review states are never guessed. Applied runs are skipped on
restart; failed, submitting, unknown, or uncertain Notion writes require manual
reconciliation. Any raised error stops the process without automatic retries.
Below-threshold or otherwise blocked materials produce exit code 2 for review.
Confirmed submissions are saved locally before optional Notion synchronization.
Diagnostics go to the existing private rotating `data/recruiter.log`.

This milestone processes one approval batch and exits when complete. It does not
automatically create new approval batches, continuously rescan a frozen workbook,
or fix portal access/structured-data limitations. Start a new analysis/workflow
for another search. Recruiter outreach/follow-up drafting remains available through
the six-stage commands below. The browser agent uses the tested Lever adapter;
free-form AI browser planning and other ATS submission paths are outside this
first milestone.

### Complete six-stage workflow

Use `scripts.run_recruiter` for the complete flow. It runs locally, uses the
existing private profile and provider configuration below, and adds no package
dependencies beyond the already optional browser installation. Existing database
records and the master resume are preserved. Initialize with a verified backup
before the additive `014_recruiter_workflow.sql` migration:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter init --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter analyze --run
# Use the workflow ID printed by analyze.
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter search --workflow-id 1 --run
```

`analyze` produces 20 evidence-referenced titles, grouped by Strong fit, Stretch,
and Adjacent pivot, with 8–10 keywords per title and missing-evidence flags.
`search` searches the first ten titles and stops after exporting a ranked XLSX
workbook to private `data/recruiter-workflows/`. It prints the top ten matches.
The workbook contains Shortlist, Resume analysis, Source coverage, and Unverified
and excluded sheets. Numbering is frozen after search; refreshes require a new
workflow so approvals cannot silently move to different jobs. Spreadsheet strings
are inline text, preventing formula injection; posting URLs are clickable links.

Discovery attempts LinkedIn, Indeed, and Wellfound through public browser pages
and Greenhouse, Lever, and Ashby through configured active company boards,
printing progress for each source, configured board, posting verification, and
AI eligibility/scoring stage. The same diagnostics are retained privately in
`data/recruiter.log` (2 MB plus three rotated backups). If a command exits before
printing the workbook path, inspect the final log lines rather than assuming the
browser's last page identifies the failure. An interrupted `searching` workflow
with no saved rows can restart using the same workflow ID; it repeats discovery
and may repeat AI calls completed before the interruption.
Keep the research browser window open until discovery finishes. A closed browser
stops the search immediately. Verification warnings include safe reason codes;
zero verified postings leave the workflow incomplete without creating an approval
workbook. An older empty `awaiting_approval` workflow can also retry the same
search command; its old empty workbook contains no jobs to approve.
Browser lifecycle diagnostics distinguish page crashes, page/context closure,
and browser disconnects. `expected_cleanup=False` identifies events before normal
cleanup; the browser version is logged without page content or browser stderr.

Each
source's coverage, failures, and limits are recorded in the workbook. This is
not a claim of exhaustive global coverage: search is one accessible result page
per title, at most 1000 discovered links, and configured boards for ATS feeds.
Login gates, CAPTCHA, inaccessible pages, missing JobPosting structured data, and
unverifiable dates are reported. No bypass, private login session, or invented
listing is used. Every shortlisted URL was visited successfully at search time;
this does not guarantee that a listing remains open later.

Only the original `JobPosting.datePosted`, within the preceding seven days,
establishes recency; an ATS last-updated or republished timestamp is not substituted.
Explicit India/India-eligible remote and fresher/up-to-one-year evidence is
required. Salary below 8 LPA is excluded when annual INR data establishes it.
Missing salary, another currency, an unclear period, or a range crossing 8 LPA
remains unconfirmed. Such jobs can be reviewed, but are Caution and cannot be
automatically submitted. AI source-quote checks support these decisions; they are
not independent certification of the employer's claims.

After inspecting the spreadsheet, explicitly choose its job numbers. The following
commands are separate stages; `search` never automatically calls them:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter approve --workflow-id 1 --numbers 1,3,7
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter review --workflow-id 1 --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter materials --workflow-id 1 --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter export --workflow-id 1
```

Review covers all discovered rows, not just selected jobs, and assigns Apply,
Caution, or Skip with source-backed concerns. Market-pay comparisons remain
explicitly unverified without independent current evidence; the 8 LPA personal
minimum is enforced separately. Materials are generated only for selected jobs
with original scores above 60. They include a source-grounded resume rewrite,
a cover note under 120 words, changes, and gaps. One separate factual audit checks
the rewrite and cover note; a failed audit stops preparation. Real claims can
still require human review. Only a score-improving validated rewrite replaces the
original for this job; the master resume stays unchanged. An original score of
80–89 targets 90, with 80 remaining the submission floor. Originals already at 90+
keep their resume. Export produces numbered private DOCX/JSON materials, with the
exact upload document, score, cover note, changes, gaps and eventual outreach draft.
New preparation versions archive earlier documents and evaluations; confirmed or
uncertain submissions cannot be replaced. Saved-only tracking entries can be
submitted after approval and retain their existing personal notes.

Submit selected ready jobs using their spreadsheet numbers:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter submit --workflow-id 1 --numbers 1,3 --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter outreach --workflow-id 1 --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter export --workflow-id 1
```

Submission requires your selected workflow, an unchanged resume/document, a
current seven-day posting, Apply verdict, confirmed 8 LPA pay, resolved eligibility,
and a score of at least 80. Deselecting a job revokes its submission eligibility.
There is no daily count limit. Supported Greenhouse/Lever/Ashby forms are handled
sequentially; other sites produce a manual handoff with materials. Unknown form
questions and site verification pause. Cover-note text is available to explicitly
labeled cover-letter/note fields. File attachments or custom forms needing further
input pause rather than receiving guessed answers. Confirmed submissions appear
in Applications and synchronize to the configured existing Notion tracker with
the spreadsheet number. Timeouts after submission intent are unknown and never
automatically retried. The older `run_applications` commands also enforce the new
selection, reviewed-material, and submission gates; old prepared runs are not
grandfathered into automatic submission.

Outreach searches for a verifiable contact on the posting or in accessible LinkedIn
company-recruiter profiles. It distinguishes a company recruiter from proven
ownership of a vacancy. Missing or inaccessible contacts are explicitly reported.
Messages are under 90 words and end with a question. They mention applying only
when the local tracker has an applied/interview/offer/rejection history for that
job; otherwise they express interest. These are drafts, never sent by this worker.

For follow-ups, configure the persistent Notion integration described below and
use its existing due dates. Without that integration, explicitly schedule local
dates; the worker never invents a follow-up schedule:

```powershell
# Local tracking only; use an actual confirmed application ID, not a spreadsheet number.
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter schedule --application-id 1 --date 2026-11-02
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter followups --run
.\.venv\Scripts\python.exe -B -m scripts.run_recruiter sync-notion --run
```

`followups` writes exact message drafts for saved due dates in the current Monday
through Sunday week in India (UTC+05:30, matching Asia/Kolkata). With Notion enabled,
manage follow-up dates in the existing Notion database; local `schedule` does not
modify Notion. It never sends messages or changes contact history. Failed/uncertain
Notion writes retain local submission records and never cause resubmission.

Offline verification:

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_recruiter_workflow tests.test_personal_applications
.\.venv\Scripts\python.exe -B -m unittest tests.browser_checks
```

Live source compatibility, generated resume layout, and real provider/account
connectivity still need verification before unattended use. All automated checks
use synthetic inputs and intercepted browser pages.

### Configuration and supporting browser commands

The optional worker uses a visible local Chromium browser for direct Greenhouse,
Lever and Ashby postings. It is separate from the existing fetch/scoring workers and
does not change your master resume or its saved match scores. Other sites and
unrecognized forms pause for review. Live site compatibility has not yet been
verified; passing local fixtures does not establish support for every ATS form.

Rules: only original Groq scores strictly above 60 are candidates. A validated
upload document must score at least 80 before submission. Originals from 80 to 89
get a 90 target, with 80 still the submission minimum. Originals already at 90 or
higher retain the original resume. The full recruiter workflow generates one
rewrite proposal with source-line references, checks for invented numbers, and
runs a separate factual audit against the original. Unsupported claims stop
preparation. A rewrite is retained only if its validated score improves;
score improvements are not guaranteed. The original and revised documents are scored with the same configured
Groq model/rubric; the best validated document is kept. Local similarity rankings
are not accepted as application fit scores.

Editable recruiter instructions live in `backend/recruiter_instructions.md`.
The complete file is loaded into each scoped Gemini request: your recruiter
context and all six workflow stages, including the stop after the search
spreadsheet and explicit selection of jobs before later stages. This includes
India or India-eligible remote, fresher/up to one year, an 8 LPA annual minimum,
and resume-evidence constraints. Keep the `## Workflow` separator intact. A final
scope instruction limits each call to its own JSON response. Python owns search,
files, approvals, submission, and tracking. The full workflow below implements
those stages and enforces its own India/India-eligible remote, up-to-one-year,
seven-day posting and annual INR 8 LPA checks. Saved dashboard preferences are
not overwritten. An explicitly selected workflow posting can come from a company
outside existing subscriptions; that selection does not subscribe the account.

Install the optional dependency and its browser inside the repository:

```powershell
.\.venv\Scripts\python.exe -B -m pip install -r requirements-browser.txt
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path (Get-Location) 'data/browser-binaries'
.\.venv\Scripts\python.exe -B -m playwright install chromium
.\.venv\Scripts\python.exe -B -m pip check
.\.venv\Scripts\python.exe -B -m unittest tests.browser_checks
```

Use process environment variables for `GROQ_API_KEY`, `GEMINI_API_KEY`, and an
explicit supported `GEMINI_MODEL`. This local worker does not load `.env`
automatically. Keep keys private; never put them in the profile or frontend.
If a provider request fails, the CLI prints the HTTP code and a fixed safe
diagnostic for recognized key, billing, model, token-limit, or schema errors.
It never prints the provider's raw response, request, resume, or credential.
Full recruiter workflow requests also log the endpoint/model, redacted authentication, key length and
format checks, detected-proxy flag, generation configuration, and input sizes.
Responses log status, selected non-cookie headers and byte count. Only recognized
generic error text is printed; arbitrary response text and successful bodies are
withheld. Credit balances are not supplied by generateContent: verify billing in
Google AI Studio rather than interpreting these logs as a credit-balance check.
After a failed `analyze`, correct the reported issue and rerun `analyze --run`;
do not repeat `init` just to diagnose a provider error. No retry is automatic.
Full recruiter generation requests allow 10 seconds to connect and 180 seconds
of read inactivity (previously 90 seconds), to accommodate thinking-model latency.
Both limits appear in request diagnostics. A timeout does not confirm whether
Google processed or billed the request; check the project before repeating calls.
The full workflow sends the complete saved resume to Gemini for analysis,
rewriting and factual auditing, alongside the relevant job/contact evidence.
The older section-ordering-only call withholds its first identity block. Groq
receives the complete resume for scoring. Review provider data handling before use;
Google's unpaid-service terms prohibit submitting personal or confidential
information. Select an appropriate billing-enabled project for personal resume
processing. See [Gemini terms](https://ai.google.dev/gemini-api/terms).

Copy `scripts/application_profile.example.json` to the ignored private path
`data/application-profile.json`, only if that destination does not already exist.
Replace its placeholders with your explicit local user ID, matching verified
email, and approved answers. It intentionally starts with invalid user ID 0.
Use exact visible form labels as answer keys, with string values. Consent
checkbox answers must be explicit `yes` or `no`; the worker never guesses consent,
work authorization, salary, sensitive demographic answers, or other questions.
Missing required answers, login, CAPTCHA, OTP, radio controls, and changed forms
pause before submission. Recognizable headings such as Education, Skills,
Experience, and Projects are needed for automatic section ordering. Review the
source resume's extracted text and layout first.

Notion is optional. Create a private Notion integration, share your existing
tracker with it, and configure both `STUDENTCONNECT_NOTION_TOKEN` and
`STUDENTCONNECT_NOTION_SOURCE`. For the existing Gaurav Job Applications tracker,
the data-source ID is `8e2b84c2-a7e8-4e6c-9194-44ee3e849f28` (distinct from the
database page ID). The chat's connector credentials cannot be reused by the
unattended local worker. The adapter preserves the existing schema: Company,
Role, Job link, Match score, Contact status, Application date, and Listing group.
It checks job links before applying and blocks records with existing history or
a Skip verdict. It updates/creates an Applied record only after browser
confirmation. No follow-up messages are sent and other tracker fields stay intact.

Without a Notion integration, use the existing Jobspresso Applications page.
First reconcile your previous Notion applications there, including uncertain
submissions, so they cannot be submitted twice. Only then set `history_checked`
to `true` in the private profile. A `false` value prevents live work without
Notion. Notion failures never silently disable duplicate checks.

After reviewing the additive migration, initialize the worker. This command
creates and verifies a uniquely named private SQLite backup before migrating:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_applications init --run
.\.venv\Scripts\python.exe -B -m scripts.run_applications preview
```

Preview is offline and does not create application records. Test preparation
without opening application forms, then inspect results:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_applications prepare --job-id 123 --run
.\.venv\Scripts\python.exe -B -m scripts.run_applications status
.\.venv\Scripts\python.exe -B -m scripts.run_applications export --run-id 1
```

Export writes the exact upload document into private `data/application-documents/`
without overwriting an existing changed file. Inspect its layout before enabling
unattended submissions; automated text checks do not verify visual layout.

`--run` authorizes the command's real Gemini/Groq, browser, and configured Notion
operations. Replace example IDs with your own. To submit one prepared resume or
run continuously for your chosen account:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.run_applications submit --run-id 1 --run
.\.venv\Scripts\python.exe -B -m scripts.run_applications run --run --watch
```

There is no daily application cap. Jobs are processed sequentially in bounded
database pages. Watch mode checks every 60 seconds and stops with Ctrl+C. It
does not fetch jobs; keep your existing matching process running against the
same local database. Hosted-only matches are not automatically downloaded into
the local database. Provider failures stop work without automatic retries.

Every job gets a durable run record. Confirmed submissions appear in the existing
Applications screen; its badge still reflects the master-resume match, while
notes record the uploaded resume's score and run ID. The CLI status command
shows paused/failed work, targets, final scores, and Notion synchronization state.
A pre-submission form pause with a validated 80+ document can be resumed after
fixing its cause with `resume --run-id 1 --run`, then `submit --run-id 1 --run`.
Preparation failures without a validated document require diagnosis; this version
does not automatically regenerate or erase an existing run.

`submitting` after interruption or `unknown` after a timeout means the employer
may have received the application. Check the employer's confirmation before any
manual action; these states cannot be resumed or automatically retried. Notion
write uncertainty is recorded separately as `unknown`; inspect the tracker before
reconciling it manually. `sync-notion --run` handles pending confirmed records,
but never retries uncertain writes. Local records remain authoritative for
preventing another submission. Browser traffic is restricted to the supported
ATS hosts and required listed resources; no site protection is bypassed.

The default offline suite includes the workflow/provider tests. The optional
browser suite above fulfills every browser request locally and submits only
synthetic forms. No real applications, paid-provider calls, or Notion writes are
needed for either suite.

## Remaining work

- Account lifecycle controls and verified hosted connectivity.
- PostgreSQL migration for growth beyond the SQLite beta.
- OCR for scanned resumes and broader support for complex document layouts.
- Hosted scheduling, recovery of uncertain sends, and delivery/bounce tracking.
- Email-open tracking and overall resume-quality scores shown in the mockups.
- Better role/location aliases, compensation normalization, and verified board ownership.
- Upload/database retention, deletion/export controls, and an automated backup policy.
- Dependency security audit and production quality-tool configuration.

Board discovery is a separate network command: `python -m scripts.ats_board_finder`.
It writes `data/boards/discovered_boards_batch2.csv` and does not overwrite the
verified seed CSV. Inspect discoveries before importing them. The test-profile
script is optional: `python -m scripts.add_test_user`; edit its placeholder data
first and be aware it updates any profile with the configured email.

The admin workflow monitor shows Groq Key 1?3 status and the last reported model-specific rate limits. After additive migration `019_groq_limits.sql`, hosted workers record allowlisted Groq response headers for both JD scoring and resume role extraction. Requests refer to the daily limit; tokens refer to the per-minute limit. Reset timestamps are estimates from the observed response, not confirmation of restored capacity. Keys in one organization share limits; missing readings display Unavailable. No extra Groq requests are made for monitoring. Back up the database before applying migrations and deploy the hosted API before running the updated worker.

The hosted-data local similarity worker continues to score persisted eligible jobs and check qualifying email after partial board-fetch failures. Failed boards retain previously saved data and failures remain logged. A complete fetch failure, exhausted fetch budget, scoring failure, or email failure still stops the cycle for review. The next regular fetch follows a completed cycle.

Synechron careers uses the verified Workday tenant `synechron`, site `SynechronCareers`. Apply additive migration `020_synechron_career_source.sql` after a database backup, then register `synechron` through the existing authenticated worker `sync-catalog` endpoint or company catalog seed command. It uses the existing paginated Workday listing and full-description adapter. Listing and detail access were verified; source changes and network failures can still affect coverage.

Location searches and pre-scoring preferences share offline worldwide country/city matching through the bundled compressed reference generated from pinned `geonamescache==3.0.2` (a local build dependency). The GeoNames cities500 dataset covers populated places with at least 500 residents plus its documented exceptions; it is not a complete list of every settlement. Country names, ISO codes and city aliases are normalized, including accents. Country inference from a city-only label requires an unambiguous country; explicit country context resolves duplicate names. Semicolon-separated offices keep independent context. Remote-only labels never imply a country. Unknown posting locations retain the existing permissive pre-scoring behavior, while explicit geographic results filters exclude unknowns. US state names and the existing Indian state aliases supplement the worldwide city dataset; worldwide administrative-region matching is not provided. The compact index is loaded once per process and retained in memory; the first geographic lookup has a cold-start cost. Local measurement was about five seconds and 388 MiB total process working memory for roughly 235,000 city records; verify hosted memory capacity before deployment. No job or resume data is sent to geocoding services. GeoNames data attribution and Creative Commons Attribution terms: https://www.geonames.org/export/#terms; geonamescache code is MIT licensed.

Settings > Job preferences > Matching families & titles displays the effective role families and aliases. Choose Customize families to save one to seven families, with one to twenty titles each, through the existing CSRF-protected Settings form. Overrides are private user preferences; no migration is required. They remain selected across resume changes until edited or Use Groq suggestions is saved. Review manual selections after changing a resume. Saving matching preferences marks existing fit scores stale and queues matching through the existing settings flow. Equivalent title aliases must remain in one family, and existing company, seniority and location filters still apply.

The worldwide PDF catalog contains 30 companies. Supabase, Camunda, LiveKit,
Atticus, Alpaca, Canonical, Kindred, AssemblyAI, Instrumentl, HappyCo, Wishpond,
Sourcegraph, Xapo Bank, Counterpart, Clearer.io, Metabase, CoinMarketCap,
Superside, Fingerprint, VRChat, Kinsta, Raya, CloudLinux, Passion.io and SafetyWing
use verified Ashby, Greenhouse, Lever, Workable or Pinpoint feeds with full
descriptions through the existing snapshot, matching and hosted worker paths.
Workable location-specific duplicates are combined into one posting. DuckDuckGo
is enabled by the additional migration below. The remaining four PDF entries
remain unavailable for automatic fetching until their feeds are verified.
After deploying this source revision to the hosted app
and worker, run `python -B -m scripts.seed_companies` in the hosted application
environment. This command backs up SQLite, applies migration
`024_worldwide_company_sources.sql`, seeds the catalog and activates these twenty-five
previously disabled entries without changing their IDs or subscriptions. It does
not fetch jobs, score resumes or send email. The next existing worker cycle can
fetch selected enabled companies. Read-only live checks are available with
`python -B -m scripts.check_career_sources supabase camunda livekit atticus alpaca canonical kindred assemblyai instrumentl happyco wishpond sourcegraph xapo counterpart clearer metabase coinmarketcap superside fingerprint vrchat kinsta raya cloudlinux passion safetywing`.

Migration `034_remote_employer_sources.sql` extends the source allowlist for
HighLevel, GitLab, Grafana Labs, Wikimedia Foundation, Remote.com, Atlassian,
Toptal, Deel, Elastic, Zapier, Automattic, Shopify and GitHub. Supabase and
Canonical retain their existing entries; DuckDuckGo now uses its verified Ashby
board and is enabled by the catalog seed/sync alongside the new sources.
Deploy through the existing backup-producing release process before syncing
the catalog or restarting workers. The standard seed command retains IDs,
subscriptions and job history. Remote.com, Atlassian, Deel and Shopify use their
official public APIs or server-rendered career data, with additive observations
and full descriptions resolved only for scoring candidates. Deel details stay
on its explicitly allowlisted `jobs.deel.com` host. Existing seniority,
subscription, location and role filters still determine which fetched jobs
appear or get scored; remote listings do not imply India eligibility.

Migration `035_additional_remote_employers.sql` adds Drivetrain, Smart Working
Solutions, Sprinto, Jobgether and Weekday without duplicating HighLevel's entry.
Their verified Lever board IDs include the case-sensitive `Sprinto` and
`weekdayworks`. Jobgether is explicitly labelled as a hiring platform and uses
paginated India listings with bounded requests and additive observations; a
failed later page preserves the successfully fetched jobs without closing other
postings. Drivetrain also uses paginated additive observations because its board
includes an empty-description posting; such postings are withheld with a warning
while valid later postings remain available. Weekday is also labelled as a hiring platform, so confidential partner
roles are not presented as confirmed direct-employer vacancies. Existing
seniority filters remain in effect, including for the senior roles in supplied
lists. These additions need the same backed-up hosted migration and catalog
seed/sync before the live worker can fetch them.


### Recent funding discovery

The Funded page lists funding announcements published within the last 90 days.
Jobs supports an optional Recently funded first sort; match scores and eligibility
filters remain in effect. Announcement publication dates are a proxy for funding
dates. RSS feeds may expose less than 90 days of history, so coverage is partial.
Discovery reuses matching registered Greenhouse, Lever and Ashby companies and
can discover new Greenhouse, Lever and Ashby boards when the board or an ATS
posting supplies a matching employer name. Non-obvious slugs and boards without
matching employer metadata may require verified catalog registration. No automatic subscription or scheduled discovery is added.

Before use, back up the database and apply additive migration
`058_funded_companies.sql` through the existing migration process.
`python -B -m scripts.run_funding_discovery` reads live feeds/boards and rolls back
funding changes; `--run` saves them. Both require explicit authorization for network
access. With --run, the command also fetches and stores jobs from active boards linked
to funding within the window. The existing matching worker scores eligible jobs
using its configured company selection. The discovery command does not migrate
the database, score jobs or send email.

Every discovery run also retries saved unlinked leads within the 90-day
window, even after their headlines have dropped out of RSS. Use
`python -B -m scripts.run_funding_discovery --catalog-only --run` to link saved
leads to unique existing catalog matches without network calls. Omit `--run`
to preview those links.

Zoom uses the verified Workday tenant `zoom`, site `Zoom`. Migration
`060_verified_zoom.sql` enables an existing Zoom record, preserving its ID.
On a fresh database, the existing catalog seed registers the source.

Migration `061_verified_enterprise_career_feeds.sql` registers Standard Chartered
(SAP), TIAA (Workday Search), Nike (Workday international nke), NielsenIQ
(SmartRecruiters India), and Whatfix (Trakstar). Apply through the backed-up migration process. Nike's
US Workday site is separate. The international feed can stop mid-pagination,
so the worker preserves prior observations when a later page fails.

Migration `062_verified_uscreen.sql` enables the public Uscreen BambooHR board
while preserving the existing company ID.

### Durable direct-feed recovery

The continuous hosted worker keeps per-company recovery state in
`data/feed_recovery.db`. Back this file up with the worker's local data when
moving the worker. Downloaded feeds and the exact outstanding transfer survive
restarts. Each scheduler pass attempts each due company once. Failures remain
pending with exponential backoff from one minute to one hour; successful feeds
refresh every 30 minutes. Existing saved hourly deadlines honor the shorter
interval on the next scheduler pass. The scheduler checks for due work every
minute. Direct feeds use the existing four-download limit, with source-owned
request sessions and at most four admitted downloads/results. Completed downloads
can be saved while another source is slow. The coordinator alone accesses recovery
SQLite state and hosted receipts/uploads; hosted writes remain serialized. Each
prepared feed retains the 64 MiB limit and the durable spool retains its 512 MiB
limit. Stopping prevents further admissions/uploads; already started downloads
observe cancellation between pages, response chunks and retry waits. Prepared
results are journalled for the next run; interrupted sources remain due for
refetching. Individual socket timeouts still bound in-flight requests. Scoring remains
independent, and web discovery retains the local worker's hourly cadence.

Apply additive migration `064_feed_transfer_receipts.sql` after a verified
database backup, and deploy the hosted endpoint before restarting the worker.
Receipts commit atomically with jobs and matching tasks. After a timeout the
worker checks the receipt before replaying its exact request. A newer transfer
or changed catalog invalidates stale pending content. Every batch must have an
acknowledged job count and content digest before a company is marked saved.
An HTTP 400 validation rejection clears the rejected local payload so the next
scheduled attempt reads the source again; previously acknowledged jobs remain.
Timeouts and server errors retain the exact pending request for reconciliation.
A definitively rejected stale transfer resets accumulated network backoff and
becomes eligible for a fresh catalog and payload on the next recovery round.
Due failed or uncertain feeds run before routine refreshes of saved feeds; retry
cooldowns remain enforced and each feed gets at most one attempt per bounded round.
Feed uploads allow 30 seconds for connection/upload socket operations and 90
seconds for response reads, accommodating large batches on slower connections.
Large feeds retain the existing additive ingestion policy; unseen jobs are not
closed by individual batches. Incomplete or repeated pagination stays pending.
Wipro, JPMorgan, PwC, Bank of America and Salesforce transfer validated additive observations even
when coverage is incomplete. Their receipt-verified jobs are retained, but the
company remains pending with `coverage_incomplete`, retries after 30 minutes,
and does not advance its last complete-fetch timestamp. Oracle's explicit
`ORA_DELETED` records are withheld; paging advances by source positions.
Google pagination uses the official date ordering because default relevance
ordering repeats job IDs between pages. Salesforce inventories use the official
job-category partitions when there is more than one page: category counts must
sum to the global total, every category must return distinct jobs, and the final
global total and distinct union must agree for complete coverage. A category with
repeated IDs gets one bounded reconciliation pass. Salesforce's approved additive
mode retains validated observations when inventories change or a nameless
`JR` listing has no public title or URL; conflicting observations are withheld,
and these runs remain explicitly incomplete. Strict callers reject those runs.
Read-only source requests recover from HTTP 429/502/503/504 in at most three attempts
within the fetch deadline, respecting valid `Retry-After` cooldowns. Permanent
HTTP errors, certificate errors and malformed job data remain failures.
Discovery-only company rows are labeled as web discovery, not missing or failed
direct feeds. They are excluded from direct-feed attention counts and board checks;
their discovered jobs and last-seen timestamps remain visible.
PwC and Bank of America's nameless Workday slots are excluded only when the official sitemap
independently confirms the same number of unavailable (`null`) URLs. Pagination
still counts those source slots, and unexpected omissions or changed counts fail.
Read-only career searches and detail requests retry interrupted connections or
reads at most three times, waiting one then two seconds within the existing
source deadline. Certificate errors, permanent HTTP rejections and invalid data are not retried.
Ordinary Greenhouse, Lever and Ashby boards also retry interrupted read requests
at most three times with one- and two-second waits, respecting cancellation and
the fetch deadline. They do not retry certificate errors, HTTP rejections or invalid data.

Recovery cannot repair a removed board, revoked credential, or incompatible
source response by retrying. Such failures remain visible in worker health and
the recovery database (`status`, `error`, `attempts`, `due`, `last_success`, and
`job_count`). Logs report aggregate saved/pending coverage and per-company error
types and HTTP status codes. Hosted database failures log the endpoint and numeric
SQLite error code without private exception text. A saved company means the configured feed completed
and its returned jobs were acknowledged, subject to existing source scope and
eligibility filtering; it does not imply discovery-only or disabled boards were
fetched. Spool limits are 64 MiB per company and 512 MiB total; reaching a limit
leaves the company pending and reports an error.
The administrator health view marks a successful company fetch older than one
hour as stale (two expected refresh intervals), retaining its last success time
and saved count for diagnosis. A past success does not imply current coverage.

### Imported ATS board inventory

`ats_companies.csv` can be registered in the additive `ats_board_catalog` inventory.
The administrative **ATS board catalog** page lists every imported platform and
board URL, with search and pagination. CSV live flags and job counts retain their
reported provenance; blank values remain unknown. Exact existing board identities
are linked without changing company IDs, subscriptions, jobs or activation flags.
Registration does not activate new feeds or bypass the existing worker limits.

After backing up the database and applying migration `069_ats_board_catalog.sql`,
preview with `python -B -m scripts.import_ats_boards ats_companies.csv --database data/jobs.db`.
Add `--apply` to register the complete validated file in one transaction. Repeating
the same import inserts no duplicate boards; the command verifies every unique
input board is present before committing. All eight supplied platforms are
supported for registration, including EU board URLs and Workday tenant roots.
Live listing/detail verification and adapter activation remain separate steps.

Queued deterministic scoring first requests up to three candidates for accounts
without a current active match. A second pass handles up to 16 candidates per
account. The authenticated `score-batch` route checks each result against the
latest resume, job and preferences. Oversized batches split before upload.
This path uses stored role profiles, locally evidenced suggestions for missing
profiles, the installed CPU model and previously reviewed terms. It makes no
Gemini or Groq requests. Independent provider, discovery and email workflows
are outside this scoring path.

The deterministic worker checks the authenticated `/internal/worker/scoring-contract`
before loading its scoring model. Scorer, weights, evidence, parser and taxonomy
versions must match the deployed server. A mismatch leaves jobs queued, reports
failed scoring health and preserves independent fetching; the existing reconnect
interval checks for a corrected deployment. Deploy the matching server release
before restarting a changed worker. Result validation remains strict.

For a release that changes matching or role suggestions, verify both the
PythonAnywhere app and the Windows matching worker before reporting completion:

1. Confirm PythonAnywhere activated the intended Git commit.
2. From the checkout that the scheduled task will launch, load the existing
   private worker configuration and run `verify_scoring_contract` with
   `HostedClient` from `scripts.run_cloud_worker`. Close the client after the
   check. This reads the live contract without claiming work or sending mail.
3. Confirm the scheduled task points to that checkout and restart it when its
   code changes. Keep the prepared local model and existing worker lock.
4. Check fresh scoring logs after the restart. Confirm that the worker starts a
   scoring batch without a contract mismatch. If eligible work is queued,
   verify that suggestions or scores are saved. If the queue is empty, record
   that only worker startup and compatibility were verified.

The GitHub deployment workflow confirms web activation, then waits up to three
minutes for a fresh acknowledgement from the scheduled Windows worker. If it
times out, the web release may already be active, but the rollout is incomplete.
Update or restart the PC worker and check its logs. Acknowledgement verifies
contract compatibility and model startup. Check saved results separately when
eligible work was queued.

Hosted matching prefers openings with a description already stored. If a
description fetch fails, migration `084_job_description_cooldowns.sql` lets the
worker defer that posting across all accounts for 30 minutes and continue with
other eligible openings. Deferred postings stay active and become eligible
again when the cooldown expires. The queue keeps their matching tasks open.
Confirmed closures use the existing retirement flow across company sources,
which keeps posting and score history. An official detail HTTP 410 can retire
a posting on a verified company source or linked ATS board. Some sources also
provide stronger source-specific evidence, such as an identity-checked Google
Careers page that says “Job not found.” Ambiguous responses use the cooldown.

### Durable catalog verification

Migration `070_catalog_ingestion.sql` preserves existing company identities and
extends ATS storage to all eight imported platforms. Migration
`071_apollo_official_ashby.sql` moves Apollo.io to its current official Ashby board
while retaining subscriptions and posting history.

The queued worker runs independent direct-feed, catalog and scoring loops.
Catalog listings use 16 threads and detail preparation uses four. Both loops
share 20 download slots with additional provider limits. Hosted writes stay
serial. The worker batches up to 16 activations or reports per request to
`catalog-batch`. Deploy the hosted routes before restarting the worker.
Catalog work
is paginated and journaled in `data/catalog_recovery.db`. A restart resumes exact
pending transfers and reconciles uncertain acknowledgements before uploading again.
Complete listing inventories are checked before missing postings can be retired;
source failures never mean an empty successful board. Root-only Workday URLs need
an officially confirmed site before activation.

Scheduled catalog reads target the URLs in `scripts/refresh_roster.csv` every
30 minutes. The worker also drains outstanding transfers outside that roster.
Scheduled direct company fetches also use the roster, including linked ATS boards and
the YC feed that reads individual roster employer pages. Admin Companies lists
every roster entry, and the ATS board list shows the roster's registered boards.
The full ATS inventory is retained for future use.
Migration 085 adds five Lever boards to populated catalogs without replacing
existing records. For a new catalog, include `scripts/refresh_lever_boards.csv`
in the inventory imports after loading the main catalog.
YC employer pages use the direct YC feed. The local journal records hashes of
acknowledged eligible jobs. Remote descriptions with the same listing version
are reused for up to 24 hours. Missing details are retried without retiring
jobs or discarding valid sibling postings. Workday rows with no usable title
or application path cannot be scored and prevent retirement for that scan.
A changed profile, changed job or missing active
hosted ID requires another upload. Catalog health marks roster sources stale
after one hour and other catalog records after 48 hours. Existing
feeds retain a 30-minute target and one-hour stale threshold. Settings searches
the full active company catalog, preserving selected companies across result pages.
Only jobs eligible for current verified role profiles and account filters are
hosted. The measured hosting quota requires a 16 MiB aggregate catalog posting-JSON
budget; HTTP 507 retains pending local payloads and reports unresolved capacity.
The admin board catalog distinguishes imported CSV observations, pending sources,
verified listing/eligible/saved counts and failures. Registration alone is not
proof of successful fetching or scoring.


## Reach Out packs

Hosted deployments disable Reach Out even when the environment enables it.
Local installations can set `REACH_OUT_ENABLED=0` for the same behavior.
This closes Jobs outreach routes, blocks new checkouts and hides purchase
links and waitlist controls. Existing subscription management and
signed payment webhooks remain available. Pause any previously shared reusable
payment pages in Razorpay if they should stop accepting payments.

Signed-in users start with five email reveals and one company search. An
administrator grants a 50-reveal or 100-reveal pack after verifying the captured
payment, amount and buyer in Razorpay. Configure the reusable payment pages
through the two `RAZORPAY_REACH_OUT_*_PAYMENT_LINK` settings. Apply migrations
`077_reach_out_billing.sql`, `078_reach_out_email_packs.sql`, and
`079_reach_out_pc_lookups.sql` after taking a verified backup.

Hosted company searches and email reveals run on the PC using
`python -B -m scripts.run_contact_worker`. Configure the existing private HTTPS
origin, worker credential, and `PROSPEO_API_KEY` in the PC's `.env`. Restart the
PC worker on the same release after the hosted deployment. The hosted app
reserves provider credits before a claim and records the user's credit when
an eligible result is saved. Email addresses remain private until a reveal.
An expired claim is never reassigned because the provider may have charged it.
Keep the PC awake to process requests. The local development app can still
call Prospeo directly.

## Admin Reach Out

The separate administrator contact preview reuses saved company contacts or
queues a lookup for the authenticated PC worker. Run
`python -B -m scripts.run_contact_worker` with the existing private HTTPS site
origin, worker credential and `PROSPEO_API_KEY` in the PC's `.env`. The host keeps
the authoritative contacts database; the Prospeo key stays on the PC. Claims use
a fifteen-minute lease and results require matching run/claim tokens. The worker
polls every ten seconds, performs at most one search and five email reveals per
company, and obeys Free-plan credit checks and request spacing. No mobile lookup
or email sending is performed. Failed/uncertain requests are not silently retried.
Keep the PC online and use Check results on queued searches.

Draft generation runs on the host with private `GEMINI_API_KEY` and `GEMINI_MODEL`.
Choose General job enquiry, Ask for a referral, or Networking introduction.
Changing purpose preserves edits until Regenerate is clicked. Each person keeps
their own choice while the page remains open. Drafts are editable and are not sent.
Session expiry and non-JSON responses show actionable messages and preserve other
edited drafts on the open page. Copy drafts before signing in and reloading.

Only named, provider-verified work addresses with supported current hiring roles
are accepted. Generic/masked addresses and unrelated roles are excluded. Provider
verification and employer records are stored as evidence, not represented as fetched
public quotations. Empty category tabs and provider badges are hidden. Use
provider credentials that are authorized for the users of each flow.

### Resume relevance shortlist

The **Refresh Relevance** workflow prepares the Relevance shortlist in a separate
PythonAnywhere console process on an hourly schedule. It prioritizes accounts
without a published summary, refreshes other summaries at most daily unless
profile inputs change, and reserves CPU time for other operations on the free
host. It uses the same console and concurrency group as deployment. For local development, run
`python -B -m scripts.refresh_relevance_snapshots` to publish one pass.
Profile changes invalidate the published shortlist. During catalog updates,
unchanged shortlisted roles and saved results remain available. Page and status
requests apply current reranking results without scanning the catalogue.

Jobs → Relevance shows cached MiniLM matches immediately and updates progress
while the separate PC worker indexes eligible postings and reviews the top ten
with the trained Qwen3-Reranker-0.6B adapter. The shortlist uses current resume,
preferences, company subscriptions and account eligibility. Qwen orders only
those ten; remaining initial matches follow them. This is a reading order,
not a hiring probability or a replacement for the existing fit scores/digests.
No model inference runs in a web request and no training runs on resume updates.

Migration `074_job_relevance.sql` is additive. Back up the target database before
applying migrations with `.\.venv\Scripts\python.exe -B -m backend.migrate`.
The offline export uses the existing experiment environment (PEFT is not added
to application dependencies):
`.\.venv-model-comparison\Scripts\python.exe -B -m scripts.export_relevance_model`.
It creates a new `data/models/qwen-small-relevance-v3` directory, checks the
approved adapter checksum, every saved tensor, and merged/reloaded prediction
parity in both the exporter and a fresh process, and refuses
to overwrite an existing export. The application environment loads only local
safetensors and verifies the export manifest. Float32, four CPU threads, the
original yes/no prompt and a 3,072-token head/tail budget preserve the selected
comparison configuration; long documents are explicitly bounded that way.

After deployment/migration approval, run one explicit background cycle with
`.\.venv\Scripts\python.exe -B -m scripts.run_relevance_worker`.
It uses the existing private HTTPS origin and worker bearer key, indexes at
most 1,000 missing pairs per cycle and reranks at most ten jobs per user within
a one-hour cycle budget. Run another cycle explicitly to continue a large
initial index. It does not fetch new feeds or send emails. Description preparation
may use the existing public posting reader. Nothing is scheduled automatically.
Completed pairs are cached by user, current inputs and model version; stale
or ineligible work is rejected. Each saved pair updates progress, and interrupted
ownership becomes reclaimable after ten minutes. Failed inference stops that
input snapshot for inspection; change inputs or deliberately reset its isolated
task after diagnosis before trying again. No automatic provider retries occur.

Offline checks:
`.\.venv\Scripts\python.exe -B -m unittest tests.test_job_relevance tests.relevance_browser_checks`.


### Voluntary tips

Support accepts one-time tips from signed-in users. Apply migrations
`082_test_tips.sql` and `083_live_tips.sql` through the usual backed-up
release process. Hosted checkout uses `LIVE_RAZORPAY_KEY_ID` and
`LIVE_RAZORPAY_KEY_SECRET` from the private environment. Local checkout
uses the Razorpay test keys. Confirmed payments appear at `/admin/tips`
after the contributor checks payment status in Support.

## Job text, storage limits and failure emails

The hosted database never keeps job descriptions. The worker PC fetches them, uses
them for scoring and keeps a compressed copy in `data/job_text_cache.db` (500 MB at
most, least recently used removed first). Deleting that file is safe: it refills as
sources refresh. The server stores a digest of each description plus the India
eligibility and stipend facts its filters need. A resume, outreach or review action
that needs the text asks the PC for it; the answer expires after an hour.

New jobs are refused with HTTP 507 when the database holds 350 MB, before the hosting
quota can take the site down. The PC keeps refused work and retries. Closed jobs older
than 30 days are removed unless a score, application or other record refers to them.

Set `ALERT_EMAIL`, `DIGEST_FROM_EMAIL` and `GMAIL_APP_PASSWORD` in the worker PC's
private `.env` to receive failure emails: storage filling, site errors, a stopped or
failing agent, paused match emails, or a nearly full PC disk. A problem sends one
email when it starts, a daily reminder and one when it ends. The **Monitor
production** workflow covers what the PC cannot report itself (a broken site, a PC
that is off, expiring hosting) and needs the same three values as Actions secrets.

Deploy the server and restart the PC worker from the same revision. To shrink an
existing database, work on a verified downloaded copy; the source is never changed:

```powershell
.\.venv\Scripts\python.exe -B -m scripts.shrink_job_text source.db smaller.db
```

### Score reports

Every score is kept. The evidence report behind it is stored compressed in
`scores.deterministic_json` (`backend/score_reports.py`) inside a 120 MB allowance.
When the allowance is used up, reports are removed in this order: outdated scores,
then the lowest scores, and last the reports that someone asked to see again. The
score, job lists, filters and emails keep working. Opening a match whose report was
removed asks the PC worker to rebuild it, which takes about a minute and needs the PC
to be on. Hosted cleanup compresses reports saved by earlier releases in batches.
Never edit the released compression dictionary; add a new format byte instead.
