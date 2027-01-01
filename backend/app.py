"""Authenticated Jobspresso application with automatic background matching."""

import hmac
import hashlib
import json
import os
import re
import secrets
import sqlite3
from time import perf_counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, flash, g, jsonify, redirect, render_template, request, session, url_for
from werkzeug.utils import secure_filename

from backend import accounts, admin, automatic_matching, cloud_worker, email_unsubscribe, feedback, google_accounts, groq_limits, hosting, job_text, matching_tasks, resumes, scoring_feedback, store, tracker_analytics, workflow_monitor
from backend import reach_out_billing, reach_out_packs, score_reports
from backend.pipeline_skeleton import GROQ_API_KEY, extract_job_description, get_unsent_top_matches

ROOT = Path(__file__).resolve().parents[1]
NAVIGATION = (("dashboard", "Dashboard"), ("jobs", "Job matches"),
              ("resume", "My resume"), ("applications", "Applications"),
              ("analytics", "Analytics"), ("settings_page", "Settings"))


def utc_now():
    return datetime.now(timezone.utc)


def create_app(database_path=None, upload_dir=None):
    origin, hosted, signing_key = hosting.application_settings()
    application = Flask(__name__, template_folder=str(ROOT / "frontend/templates"),
                        static_folder=str(ROOT / "frontend/static"))
    application.config.update(SECRET_KEY=signing_key, SESSION_COOKIE_SECURE=hosted,
                              MAX_CONTENT_LENGTH=resumes.MAX_UPLOAD_BYTES + 65536,
                              SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                              REACH_OUT_ENABLED=not hosted and os.environ.get("REACH_OUT_ENABLED", "1") == "1")
    database = Path(database_path) if database_path is not None else ROOT / "data/jobs.db"
    uploads = Path(upload_dir) if upload_dir is not None else ROOT / "data/uploads"
    asset_versions = {
        path.relative_to(application.static_folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        for path in Path(application.static_folder).rglob('*')
        if path.is_file() and path.suffix in {'.css', '.js', '.svg'}
    }

    @application.url_defaults
    def version_static_assets(endpoint, values):
        if endpoint == 'static' and values.get('filename') in asset_versions:
            values.setdefault('v', asset_versions[values['filename']])

    def connection():
        if "database" not in g:
            g.database = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
            g.database.row_factory = sqlite3.Row
            g.database.execute("PRAGMA foreign_keys=ON")
        return g.database

    @application.teardown_appcontext
    def close_database(error):
        conn = g.pop("database", None)
        if conn is not None:
            conn.close()

    def context():
        user = getattr(g, "user", None)
        settings = store.settings(connection(), user["id"]) if user else store.DEFAULT_SETTINGS
        has_resume = bool(user and user["resume_text"].strip())
        has_email = bool(user and user["email"].strip())
        # Legacy profiles still follow all companies until they save explicit choices.
        has_companies = bool(user and (not settings["subscriptions_configured"] or
            connection().execute("""SELECT EXISTS(SELECT 1 FROM company_subscriptions sub
                JOIN companies c ON c.id=sub.company_id WHERE sub.user_id=? AND c.active=1)""",
                (user["id"],)).fetchone()[0]))
        return dict(user=user, settings=settings, has_resume=has_resume, has_email=has_email,
                    has_companies=has_companies, setup_pending=bool(user and not (has_resume and has_email and has_companies)),
                    navigation=NAVIGATION, active=request.endpoint, message=None, matches=[], companies=[],
                    digest=[], trend=[], metrics=None, page=1, pages=1, search="", company=0, min_score=0,
                    location="", job_type="", sort="best", days=0, only_mine=0, application_counts={}, stale_count=0,
                    by_company=[], skills=[], saved_searches=[], selected=None)

    def render(page, data, status=200):
        html = render_template(page + ".html", script_nonce=getattr(g, "script_nonce", None), **data)
        mark_time("render")
        return html, status

    def mark_time(stage):
        if "timing_start" in g:
            now = perf_counter()
            g.timings[stage] = round((now - g.timing_last) * 1000, 1)
            g.timing_last = now

    def filter_arguments(fields):
        """Restore applied filters; explicit selections replace the saved set."""
        saved = session.get('page_filters', {}).get(request.endpoint, {})
        explicit = any(field in request.args for field in fields)
        arguments = {} if explicit else dict(saved)
        arguments.update(request.args.to_dict())
        if explicit:
            g.page_filters = {field: arguments[field].strip() for field in fields if field in arguments}
        return arguments

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    application.jinja_env.globals["csrf_token"] = csrf_token

    @application.before_request
    def protect_local_actions():
        if request.method == "GET" and request.endpoint in {"jobs", "resume", "admin.page"}:
            g.timing_start = g.timing_last = perf_counter()
            g.timings = {}
        allowed = (origin.removeprefix("https://"),) if hosted else ("localhost", "127.0.0.1")
        if request.host.split(":")[0].lower() not in allowed:
            return "This hostname is not configured for Jobspresso.", 403
        g.user, g.account = None, None
        if request.endpoint == 'static':
            return None
        if request.endpoint == "reach_out_webhook":
            # Razorpay authenticates this endpoint with the signed raw request body.
            return None
        if request.endpoint == "mcp_endpoint":
            # The protocol endpoint authenticates a bearer credential without using cookies.
            return None
        if request.blueprint == "worker":
            if not cloud_worker.authenticate():
                return {"error": "Worker authentication required"}, 401
            if request.content_length is not None and request.content_length > cloud_worker.MAX_BODY_BYTES:
                return {"error": "Worker request too large"}, 413
            return None
        user_id, version = session.get("user_id"), session.get("session_version")
        if type(user_id) is int and type(version) is int and database.is_file():
            account = connection().execute("SELECT a.* FROM accounts a JOIN users u ON u.id=a.user_id WHERE a.user_id=? AND a.session_version=? AND a.email_verified=1 AND u.active=1",(user_id,version)).fetchone()
            if account:
                g.account = dict(account)
                g.user = dict(connection().execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone())
        public = {"accounts.login", "accounts.register", "accounts.registration_code", "accounts.forgot", "accounts.reset",
                  "dashboard", "feedback.submit", "unsubscribe_page",
                  "google_accounts.login", "google_accounts.callback", "google_accounts.complete_link", "accounts.verify_account", "static"}
        if request.url_rule is not None and request.endpoint not in public and g.user is None:
            if request.method == "GET":
                next_url = request.full_path[:-1] if request.full_path.endswith("?") else request.full_path
                return redirect(url_for("accounts.login", next=next_url))
            return "Sign in before making changes.", 401
        if request.endpoint and request.endpoint != "static":
            g.script_nonce = secrets.token_urlsafe(32)
        if request.method == "POST" and request.url_rule is not None:
            token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
            expected = session.get("csrf", "")
            if not token or not expected or not hmac.compare_digest(token, expected):
                return "The form expired. Reload the page and try again.", 403
        if not application.config["REACH_OUT_ENABLED"] and request.url_rule is not None:
            if request.url_rule.rule.startswith("/jobs/<int:job_id>/reach-out") or request.endpoint in {
                "reach_out_join_waitlist", "reach_out_create_subscription", "reach_out_checkout",
            }:
                return "Reach Out is currently unavailable.", 404

    @application.route("/score", methods=["POST"])
    def deterministic_score_api():
        if not request.is_json:
            return jsonify(error="Send a JSON request."), 415
        payload = request.get_json(silent=False)
        if (not isinstance(payload, dict) or set(payload) - {"job_description", "job_title", "llm_explanation"} or
                not isinstance(payload.get("job_description"), str) or
                not payload["job_description"].strip() or len(payload["job_description"]) > 200000 or
                "\x00" in payload["job_description"] or
                type(payload.get("llm_explanation", False)) is not bool):
            return jsonify(error="Provide a nonempty job_description within the request limit."), 400
        title = payload.get("job_title", "")
        if not isinstance(title, str) or len(title) > 1000:
            return jsonify(error="job_title must be bounded text."), 400
        if not g.user or not g.user.get("resume_text", "").strip():
            return jsonify(error="Save a resume before scoring."), 400

        from backend import deterministic_scoring, deterministic_store, local_embeddings, semantic_similarity
        from datetime import date
        resume_text = g.user["resume_text"]
        jd_text = payload["job_description"]
        from backend import locations, pipeline_skeleton
        filtering_user = pipeline_skeleton.account_filtering_user(connection(), g.user)
        if filtering_user['_admin_india_only'] and not locations.india_work_eligible('', jd_text):
            return jsonify(error="The job does not confirm India work eligibility."), 400
        resume_hash = deterministic_store.content_hash(resume_text)
        jd_hash = deterministic_store.content_hash(jd_text)
        score_jd_hash = deterministic_store.content_hash(title + "\n" + jd_text)
        as_of = date.today()
        version = deterministic_scoring.cache_version(
            resume_text, as_of, local_embeddings.similarity.MODEL_REVISION)
        cache_conn = sqlite3.connect(local_embeddings.CACHE_PATH, timeout=5)
        try:
            deterministic_store.initialize(cache_conn)
            cached = deterministic_store.get_score(cache_conn, resume_hash, score_jd_hash, version)
            if cached is None:
                from backend import groq_requirement_assessor
                try:
                    scorer = local_embeddings.LocalScorer(cache_path=local_embeddings.CACHE_PATH)
                except (RuntimeError, ImportError) as error:
                    application.logger.error("Deterministic scorer unavailable (%s)", type(error).__name__)
                    return jsonify(error="The local scoring model is not prepared."), 503
                try:
                    semantic = semantic_similarity.section_similarity(
                        resume_text, jd_text, scorer, resume_owner=resume_hash, jd_owner=jd_hash)
                    resume_mentions = deterministic_scoring.extraction.extract_skill_mentions(resume_text)
                    jd_mentions = deterministic_scoring.extraction.extract_skill_mentions(jd_text)
                    fuzzy_pairs = semantic_similarity.fuzzy_skill_matches(
                        resume_mentions, jd_mentions, scorer)
                finally:
                    scorer.close()
                cached = groq_requirement_assessor.score_with_review(
                    cache_conn, resume_text, jd_text, semantic, job_title=title, as_of_date=as_of,
                    fuzzy_skill_pairs=fuzzy_pairs, primary_key=GROQ_API_KEY)
                cached["explanation"] = deterministic_scoring.template_explanation(cached)
                deterministic_store.note_unmatched(
                    cache_conn, deterministic_scoring.extraction.unknown_skill_candidates(jd_text))
                deterministic_store.put_score(cache_conn, resume_hash, score_jd_hash, version, cached)
            if payload.get("llm_explanation", False):
                from backend.llm_gateway import default_gateway
                explanation = deterministic_store.get_explanation(
                    cache_conn, resume_hash, score_jd_hash, version)
                if explanation is None:
                    explanation = default_gateway().explain(cache_conn, cached, user_id=g.user["id"])
                    if explanation["explanation_source"] == "llm":
                        deterministic_store.put_explanation(
                            cache_conn, resume_hash, score_jd_hash, version, explanation)
                cached["llm_explanation"] = explanation
            result = cached
            return jsonify(result)
        finally:
            cache_conn.close()

    @application.after_request
    def protect_response(response):
        if response.status_code == 200 and g.get('user') and hasattr(g, 'page_filters'):
            saved = dict(session.get('page_filters', {}))
            saved[request.endpoint] = g.page_filters
            session['page_filters'] = saved
        if not application.testing and getattr(g, "user", None) and response.status_code < 400:
            automatic_matching.ensure_started(database, notify=request.method == "POST")
        if request.endpoint == 'static' and response.status_code in (200, 304):
            filename = (request.view_args or {}).get('filename')
            if filename in asset_versions and request.args.get('v') == asset_versions[filename]:
                response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            else:
                response.headers['Cache-Control'] = 'public, max-age=0, must-revalidate'
        else:
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'self' 'unsafe-inline'; "
            "form-action 'self' https://accounts.google.com; base-uri 'none'; frame-ancestors 'none'"
        )
        if getattr(g, "script_nonce", None):
            response.headers["Content-Security-Policy"] += (
                f"; script-src 'nonce-{g.script_nonce}'; script-src-attr 'none'"
            )
        if request.endpoint in ('workflow_monitor_page', 'jobs', 'jobs_relevance', 'settings_page', 'admin.reach_out',
                                'admin.reach_out_legacy', 'reach_out_plans'):
            response.headers['Content-Security-Policy'] += "; connect-src 'self'"
        if "timing_start" in g and g.get("user"):
            mark_time("finish")
            total = round((perf_counter() - g.timing_start) * 1000, 1)
            response.headers["Server-Timing"] = ", ".join(
                f"{name};dur={ms}" for name, ms in {**g.timings, "app": total}.items())
            application.logger.warning("Page timing endpoint=%s status=%s total_ms=%s stages_ms=%s",
                                       request.endpoint, response.status_code, total, g.timings)
        return response

    @application.errorhandler(413)
    def too_large(error):
        return render_template("error.html", code="413", title="That file is too large",
            message="Resume files must be at most 2 MB. Choose a smaller file and try again.",
            home_url=url_for("dashboard")), 413

    @application.errorhandler(404)
    def not_found(error):
        return render_template("error.html", code="404", title="We couldn’t find that page",
            message="The link may have changed. Head back to your Jobspresso workspace and continue from there.",
            home_url=url_for("dashboard")), 404

    @application.errorhandler(500)
    def internal_error(error):
        return render_template("error.html", code="500", title="Something went wrong",
            message="Your saved profile and matches are still here. Return to Jobspresso and try again.",
            home_url=url_for("dashboard")), 500

    @application.errorhandler(store.MultipleProfiles)
    def multiple_profiles(error):
        data = dict(user=None, navigation=NAVIGATION, active=request.endpoint,
                    message="This dashboard requires exactly one active profile. Multiple profiles are active.")
        return render("empty", data, 409)

    def database_error(error):
        code = getattr(error, 'sqlite_errorcode', None)
        code = code if type(code) is int and 0 <= code <= 2147483647 else None
        application.logger.error("Web data operation failed (%s): endpoint=%s sqlite_error_code=%s",
                                 type(error).__name__, request.endpoint, code)
        message = ("Saved dashboard data could not be loaded. Please try again later." if hosted else
                   "Saved dashboard data could not be loaded. Check the local database and application logs.")
        return render("empty", dict(user=None, navigation=NAVIGATION, active=request.endpoint,
            message=message), 503)

    application.register_error_handler(sqlite3.Error, database_error)
    application.register_error_handler(ValueError, database_error)
    application.register_error_handler(TypeError, database_error)
    application.register_error_handler(OSError, database_error)

    @application.route("/unsubscribe", methods=["GET", "POST"])
    def unsubscribe_page():
        token = request.values.get("token", "")
        parsed = email_unsubscribe.parse_token(token)
        user_row = None
        if parsed is not None:
            user_row = connection().execute("SELECT id,email FROM users WHERE id=?", (parsed[0],)).fetchone()
        valid = bool(user_row and email_unsubscribe.matches_account(token, user_row["id"], user_row["email"]))
        if not valid:
            return render_template("unsubscribe.html", state="invalid"), 400
        if request.method == "GET":
            return render_template("unsubscribe.html", state="confirm", token=token)
        with connection() as conn:
            conn.execute("""INSERT INTO user_settings(user_id,cadence) VALUES(?,'off')
                ON CONFLICT(user_id) DO UPDATE SET cadence='off'""", (parsed[0],))
        return render_template("unsubscribe.html", state="done")

    def populate(data):
        if not data["user"]:
            data["message"] = ("No active profile yet. Create your profile in Settings." if database.is_file()
                               else "Job data is temporarily unavailable. Please try again later." if hosted else
                               "No job database yet. Run the documented local migration command first.")
            return
        conn = connection()
        user_id = data["user"]["id"]
        mark_time("setup")
        data.update(store.summary(conn, user_id, utc_now()))
        mark_time("summary")
        data["companies"] = conn.execute("""SELECT DISTINCT c.id,c.name FROM scores s
            JOIN jobs j ON j.id=s.job_id JOIN companies c ON c.id=j.company_id
            WHERE s.user_id=? AND s.is_stale=0 AND j.is_active=1 AND c.active=1 ORDER BY c.name,c.id LIMIT 1000""", (user_id,)).fetchall()
        mark_time("companies")
        data["digest"] = [store.match(row) for row in get_unsent_top_matches(conn, user_id)]
        mark_time("digest")

    @application.get("/")
    def dashboard():
        data = context()
        if not data["user"]:
            return render("landing", data)
        try:
            args = filter_arguments(('q', 'company', 'min_score', 'location', 'job_type', 'sort', 'days', 'only_mine'))
            data.update(store.filters(args))
            history_before = (store.integer(request.args.get("history_before", "0"), 0, 9223372036854775807)
                              if getattr(g, "account", None) and g.account["is_admin"] else 0)
        except ValueError as error:
            data["message"] = str(error)
            return render("dashboard", data, 400)
        populate(data)
        if data["user"]:
            data["matches"], data["pages"] = store.matches(connection(), data["user"]["id"], data, utc_now())
            data["target_companies"] = connection().execute("""SELECT c.id,c.name,CASE WHEN c.career_source IS NOT NULL THEN 'career site' ELSE c.ats_type END AS ats_type FROM company_subscriptions sub
                JOIN companies c ON c.id=sub.company_id WHERE sub.user_id=? AND (c.active=1 OR ?=1)
                ORDER BY c.name,c.id LIMIT 1000""", (data["user"]["id"], g.account["is_admin"])).fetchall()
        if getattr(g, "account", None) and g.account["is_admin"]:
            conn = connection()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='groq_key_history'").fetchone() is None:
                application.logger.error("Admin key history unavailable: apply migration 008_groq_key_history.sql")
                data["groq_history_unavailable"] = True
                return render("dashboard", data)
            runs = conn.execute("""SELECT id,run_id,started_at,outcome FROM groq_key_history
                WHERE key_slot=1 AND (?=0 OR id<?) ORDER BY id DESC LIMIT 21""",
                (history_before, history_before)).fetchall()
            data["groq_history_next"] = runs[19]["id"] if len(runs) > 20 else None
            zone = {"UTC": timezone.utc, "Asia/Kolkata": timezone(timedelta(hours=5, minutes=30))}[data["settings"]["timezone"]]
            data["groq_history_zone"] = data["settings"]["timezone"]
            data["groq_history"] = []
            run_ids = [run["run_id"] for run in runs[:20]]
            key_rows = conn.execute("""SELECT run_id,key_slot,state,updated_at FROM groq_key_history
                WHERE run_id IN (""" + ",".join("?" for _ in run_ids) + ") ORDER BY key_slot LIMIT ?",
                (*run_ids, len(run_ids) * groq_limits.KEY_SLOT_COUNT)).fetchall() if run_ids else []
            keys_by_run = {run_id: [] for run_id in run_ids}
            for row in key_rows:
                keys_by_run[row["run_id"]].append(row)
            for run in runs[:20]:
                entry = dict(run)
                entry["display_time"] = datetime.fromisoformat(run["started_at"]).astimezone(zone).strftime("%d/%m/%Y at %I:%M %p")
                entry["keys"] = keys_by_run[run["run_id"]]
                data["groq_history"].append(entry)
        return render("dashboard", data)

    @application.get("/jobs")
    def jobs():
        data = context()
        try:
            args = filter_arguments(('q', 'company', 'min_score', 'location', 'job_type', 'sort', 'days', 'only_mine'))
            data.update(store.filters(args))
            selected_id = store.integer(request.args.get("job", "0"), 0, 2147483647)
        except ValueError as error:
            data["message"] = str(error)
            return render("jobs", data, 400)
        if data["user"]:
            conn = connection()
            user_id = data["user"]["id"]
            data["company_cards"] = request.args.get('view') == 'company'
            from backend import pipeline_skeleton
            filtering_user = pipeline_skeleton.account_filtering_user(conn, data['user'])
            eligibility_sql = ''
            if filtering_user['_admin_india_only']:
                conn.create_function('india_match_eligible', 2, lambda location, raw_json:
                    pipeline_skeleton._admin_india_job_eligible(dict(location=location, raw_json=raw_json)),
                    deterministic=True)
                eligibility_sql = ' AND india_match_eligible(j.location,j.raw_json)=1'
            data['admin_india_only'] = filtering_user['_admin_india_only']
            data["matches"], data["pages"] = store.matches(conn, user_id, data, utc_now())
            mark_time("matches")
            data["company_groups"] = []
            groups_by_id = {}
            for item in data["matches"]:
                if item["company_id"] not in groups_by_id:
                    group = dict(id=item["company_id"], name=item["company_name"], roles=[])
                    groups_by_id[item["company_id"]] = group
                    data["company_groups"].append(group)
                groups_by_id[item["company_id"]]["roles"].append(item)
            data["saved_searches"] = conn.execute("SELECT id,name,filters_json FROM saved_searches WHERE user_id=? ORDER BY name LIMIT 50", (user_id,)).fetchall()
            data["saved_searches"] = [dict(row, link=url_for("jobs", **json.loads(row["filters_json"]))) for row in data["saved_searches"]]
            if selected_id:
                row = conn.execute("SELECT " + store.MATCH_COLUMNS + " " + store.MATCH_FROM + eligibility_sql +
                    " AND j.id=? AND (?=0 OR EXISTS(SELECT 1 FROM company_subscriptions mine WHERE mine.user_id=s.user_id AND mine.company_id=c.id))",
                    (user_id, user_id, user_id, selected_id, data['only_mine'])).fetchone()
                if not row:
                    data["message"] = "This match is unavailable under your current preferences."
                    return render("jobs", data, 404)
                data["selected"] = store.match(row)
            elif data["matches"]:
                data["selected"] = data["matches"][0]
            if data["selected"]:
                score_row = conn.execute("""SELECT s.id,s.fit_score,s.scored_at
                    FROM scores s WHERE s.user_id=? AND s.job_id=? AND s.is_stale=0""",
                    (user_id, data["selected"]["job_id"])).fetchone()
                if score_row:
                    signature = scoring_feedback.score_signature(score_row)
                    data["selected"]["score_signature"] = signature
                    vote = conn.execute("""SELECT rating FROM score_feedback
                        WHERE user_id=? AND job_id=? AND score_signature=?""",
                        (user_id, data["selected"]["job_id"], signature)).fetchone()
                    data["selected"]["score_feedback_rating"] = vote["rating"] if vote else None
                if data["selected"]["report_removed"] and not data["selected"]["is_stale"]:
                    try:
                        data["selected"]["report_rebuilding"] = score_reports.request(
                            conn, user_id, data["selected"]["job_id"], utc_now())
                    except sqlite3.OperationalError:
                        # Another write holds the database; reloading the page asks again.
                        application.logger.warning("Score report request deferred (job_id=%s)", data["selected"]["job_id"])
                        data["selected"]["report_rebuilding"] = True
                try:
                    data["selected"]["description"] = extract_job_description(data["selected"])
                except job_text.JobTextUnavailable:
                    data["selected"]["description"] = None
                except ValueError:
                    application.logger.warning("Job description unavailable (job_id=%s)", data["selected"]["job_id"])
                    data["selected"]["description"] = "The saved posting has no usable description. Read the source posting before applying."
        mark_time("details")
        data['reach_out_enabled'] = bool(g.account) and application.config["REACH_OUT_ENABLED"]
        if data['reach_out_enabled']:
            from backend.reach_out import decorate_matches
            stamp = utc_now()
            reveals, searches = reach_out_packs.balances(conn, user_id, stamp)
            data['reach_credits'] = {'reveals': reveals, 'searches': searches}
            decorate_matches(conn, data['matches'] + ([data['selected']] if data['selected'] else []),
                             user_id, stamp)
        return render("jobs", data)

    @application.get('/jobs/relevance')
    def jobs_relevance():
        from backend import job_relevance
        data = context()
        data['active'] = 'jobs'
        data['relevance'] = job_relevance.published_snapshot(connection(), g.user, allow_preview=True)
        return render('job_relevance', data)

    @application.get('/jobs/relevance/status')
    def relevance_status():
        from backend import job_relevance
        state = job_relevance.published_snapshot(connection(), g.user, allow_preview=True)
        response = jsonify(html=render_template('_relevance_results.html', relevance=state), status=state['status'])
        response.headers['Cache-Control'] = 'no-store'
        return response

    def resume_draft_page(job, improved_resume, message, status=200):
        data = context()
        data.update(job=job, improved_resume=improved_resume, message=message)
        return render_template("resume_improvement.html", **data), status

    @application.post("/jobs/<int:job_id>/improve-resume")
    def improve_resume_for_job(job_id):
        if not g.account or not g.account["is_admin"]:
            return "Administrator access required.", 403
        resume_text = g.user.get("resume_text", "")
        if not resume_text.strip():
            return resume_draft_page(None, None, "Save a resume before generating a draft.", 400)
        row = connection().execute("""SELECT j.*,c.name AS company_name FROM jobs j
            JOIN companies c ON c.id=j.company_id WHERE j.id=? AND j.is_active=1""", (job_id,)).fetchone()
        if row is None:
            return "This job is unavailable.", 404
        job = dict(row)
        from backend.resume_improvement import ResumeImprovementError, improve_resume
        try:
            description = extract_job_description(job_text.for_action(connection(), row))
            draft = improve_resume(resume_text, job["title"], job["company_name"], description)
        except job_text.JobTextUnavailable as error:
            return resume_draft_page(job, None, str(error), 503)
        except ValueError as error:
            return resume_draft_page(job, None, str(error), 400)
        except ResumeImprovementError as error:
            application.logger.warning("Admin resume draft failed: job_id=%s error=%s",
                                       job_id, type(error).__name__)
            return resume_draft_page(job, None, str(error), 503)
        return resume_draft_page(job, draft, None)

    @application.get("/jobs/local")
    def retired_local_matches():
        return redirect(url_for("jobs"))

    @application.post("/jobs/searches")
    def save_search():
        data = context()
        if not data["user"]:
            return redirect(url_for("settings_page"))
        try:
            selected = store.filters(request.form)
            name = request.form.get("name", "").strip()
            if not name or len(name) > 80:
                raise ValueError("Give the search a name of at most 80 characters")
            query = dict(q=selected["search"], company=selected["company"], min_score=selected["min_score"],
                         location=selected["location"], job_type=selected["job_type"], sort=selected["sort"], days=selected["days"], only_mine=selected['only_mine'])
            conn = connection()
            with conn:
                conn.execute("""INSERT INTO saved_searches(user_id,name,filters_json,updated_at) VALUES(?,?,?,?)
                    ON CONFLICT(user_id,name) DO UPDATE SET filters_json=excluded.filters_json,updated_at=excluded.updated_at""",
                    (data["user"]["id"], name, json.dumps(query), utc_now().isoformat()))
        except ValueError as error:
            data["message"] = str(error)
            return render("empty", data, 400)
        flash("Search saved.")
        return redirect(url_for("jobs", **query))

    @application.route("/funded")
    def funded():
        data = context()
        conn = connection() if database.is_file() else None
        data["funded"] = conn.execute("""SELECT f.id,f.name,f.headline,f.news_url,f.published_at,f.company_id,
            (SELECT COUNT(*) FROM jobs j WHERE j.company_id=f.company_id AND j.is_active=1) AS open_jobs,
            (SELECT MAX(s.fit_score) FROM scores s JOIN jobs j ON j.id=s.job_id
                WHERE j.company_id=f.company_id AND j.is_active=1 AND s.user_id=? AND s.is_stale=0) AS best_score
            FROM funded_companies f WHERE julianday(f.published_at) BETWEEN julianday(?) AND julianday(?) ORDER BY f.published_at DESC LIMIT 100""", (data["user"]["id"], (utc_now()-timedelta(days=90)).isoformat(), utc_now().isoformat())).fetchall() if conn else []
        return render("funded", data)

    @application.get('/settings/companies')
    def company_options():
        query=request.args.get('q','').strip()
        try:
            page=store.integer(request.args.get('p','1'),1,5000)
            if len(query)>200 or any(ord(char)<32 for char in query):
                raise ValueError('Invalid company search')
        except ValueError:
            return jsonify(error='Search companies with up to 200 characters and a valid page.'),400
        conn=connection()
        parameters=(g.account['is_admin'],store.like_pattern(query))
        where="FROM companies WHERE (active=1 OR ?=1) AND name LIKE ? ESCAPE '\\'"
        total=conn.execute('SELECT count(*) '+where,parameters).fetchone()[0]
        pages=max(1,(total+11)//12)
        page=min(page,pages)
        rows=conn.execute('SELECT id,name,active '+where+' ORDER BY name,id LIMIT 12 OFFSET ?',
                          (*parameters,(page-1)*12)).fetchall()
        return jsonify(items=[dict(id=row['id'],name=row['name'],active=bool(row['active'])) for row in rows],
                       total=total,page=page,pages=pages)

    @application.route("/settings", methods=["GET", "POST"])
    def settings_page():
        data = context()
        conn = connection() if database.is_file() else None
        query=request.args.get('company_search','').strip()
        if len(query)>200 or any(ord(char)<32 for char in query):
            return 'Search companies with up to 200 characters.',400
        data['company_query']=query
        owner=data['user']['id'] if data['user'] else 0
        data["available_companies"] = conn.execute("""SELECT c.id,c.name,c.ats_type,c.board_slug,c.career_source,c.active FROM companies c
            WHERE (c.active=1 OR ?=1) AND (c.name LIKE ? ESCAPE '\\' OR EXISTS(
                SELECT 1 FROM company_subscriptions sub WHERE sub.user_id=? AND sub.company_id=c.id))
            ORDER BY CASE WHEN EXISTS(SELECT 1 FROM company_subscriptions sub WHERE sub.user_id=? AND sub.company_id=c.id)
                THEN 0 ELSE 1 END,c.name,c.id LIMIT 1000""",
            (g.account["is_admin"],store.like_pattern(query),owner,owner)).fetchall() if conn else []
        data["subscriptions"] = {row[0] for row in conn.execute("SELECT company_id FROM company_subscriptions WHERE user_id=?", (data["user"]["id"],))} if data["user"] else set()
        data["preferences"] = json.loads(data["user"]["preferences_json"] or "{}") if data["user"] else {}
        data["location_suggestions"] = store.location_suggestions(conn) if conn else []
        from backend import role_titles
        data['role_profile']=role_titles.current(conn,data['user']) if conn and data['user'] else None
        if request.method == "GET":
            if not conn:
                data["message"] = ("Settings are temporarily unavailable. Please try again later." if hosted else
                                    "Run the documented migration command to initialize the database first.")
            return render("settings", data)
        if not conn:
            message = ("Settings are temporarily unavailable. Please try again later." if hosted else
                       "Initialize the local database first.")
            return render("settings", dict(data, message=message), 409)
        checking_companies = False
        try:
            name, email = request.form.get("name", "").strip(), request.form.get("email", "").strip()
            university = request.form.get("university", "").strip()
            if not name or len(name) > 100 or len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or len(university) > 200:
                raise ValueError("Provide a name and valid email, within the field length limits")
            if email.lower() != data["user"]["email"].lower():
                raise ValueError("Your verified account email cannot be changed in Settings")
            year = request.form.get("graduation_year", "").strip()
            year = store.integer(year, 1950, 2100) if year else None
            cadence = request.form.get("cadence", "daily")
            send_time = request.form.get("send_time", "08:00")
            zone = request.form.get("timezone", "Asia/Kolkata")
            if cadence not in ("daily", "weekly", "off") or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", send_time) or zone not in ("Asia/Kolkata", "UTC"):
                raise ValueError("Invalid email schedule preference")
            minimum = store.integer(request.form.get("min_score", "60"), 0, 100)
            checking_companies = True
            company_scope = request.form.get("company_scope")
            if company_scope is None:
                company_ids = set(data["subscriptions"])
                subscriptions_configured = int(data["settings"]["subscriptions_configured"])
            else:
                company_ids = {store.integer(value, 1, 2147483647) for value in request.form.getlist("companies")}
                if len(company_ids)>1000:
                    raise ValueError('Choose at most 1,000 selected companies or use Any available company')
                available=set()
                ordered=sorted(company_ids)
                for offset in range(0,len(ordered),500):
                    batch=ordered[offset:offset+500]
                    available.update(row[0] for row in conn.execute('SELECT id FROM companies WHERE active=1 AND id IN ('+
                        ','.join('?' for _ in batch)+')',batch))
                if company_ids!=available:
                    raise ValueError("Select companies from the available list")
                if company_scope not in ("any", "selected"):
                    raise ValueError("Choose a valid company preference")
                subscriptions_configured = int(company_scope == "selected")
            checking_companies = False
            preferences = {}
            for key in ("roles", "locations"):
                raw = ",".join(request.form.getlist(key)) if key == "locations" else request.form.get(key, "")
                if len(raw) > 1000:
                    raise ValueError("Job preferences are too long")
                values = [value.strip() for value in raw.split(",") if value.strip()]
                if len(values) > 20 or any(len(value) > 100 for value in values):
                    raise ValueError("Use at most 20 short role/location preferences")
                preferences[key] = values
            stipend = request.form.get("min_stipend", "").strip()
            preferences["min_stipend"] = store.integer(stipend, 0, 10000000) if stipend else None
            types = request.form.getlist("employment_types")
            if any(value not in ("internship", "full-time", "part-time") for value in types):
                raise ValueError("Invalid employment preference")
            preferences["employment_types"] = types
            admin_filter_submitted = ('admin_india_filter_present' in request.form or 'admin_india_only' in request.form)
            if admin_filter_submitted:
                if not g.account['is_admin']:
                    raise ValueError('The India work-location filter is available only to administrators')
                if (request.form.getlist('admin_india_filter_present') != ['1']
                        or request.form.getlist('admin_india_only') not in ([], ['on'])):
                    raise ValueError('Invalid administrator location filter')
                if request.form.get('admin_india_only') == 'on':
                    preferences['admin_india_only'] = True
            elif g.account['is_admin'] and 'admin_india_only' in data['preferences']:
                if type(data['preferences']['admin_india_only']) is not bool:
                    raise ValueError('Invalid administrator location filter')
                if data['preferences']['admin_india_only']:
                    preferences['admin_india_only'] = True
            if request.form.get('family_mode')=='custom':
                families=[]
                for index in range(role_titles.MAX_FAMILIES):
                    if request.form.get('family_remove_'+str(index))=='on':
                        continue
                    family=request.form.get('family_name_'+str(index),'').strip()
                    raw=request.form.get('family_titles_'+str(index),'')
                    if len(raw)>2500:
                        raise ValueError('Family titles are too long')
                    aliases=[title.strip() for title in re.split(r'[,\n]',raw) if title.strip()]
                    if family or aliases:
                        families.append(dict(family=family,aliases=aliases or [family]))
                preferences['role_families']=role_titles.validate_custom(families)
            elif request.form.get('family_mode') not in (None,'suggested'):
                raise ValueError('Invalid family mode')
            elif request.form.get('family_mode') is None and 'role_families' in data['preferences']:
                preferences['role_families']=data['preferences']['role_families']
            matching_changed = (preferences != data["preferences"] or company_ids != data["subscriptions"]
                                or subscriptions_configured != data["settings"]["subscriptions_configured"])
            with conn:
                user_id = data["user"]["id"]
                conn.execute("UPDATE users SET name=?,preferences_json=? WHERE id=?", (name, json.dumps(preferences), user_id))
                if preferences != data["preferences"]:
                    conn.execute("UPDATE scores SET is_stale=1 WHERE user_id=?", (user_id,))
                conn.execute("""INSERT INTO user_settings(user_id,university,graduation_year,cadence,send_time,timezone,min_score,include_gaps,subscriptions_configured)
                    VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                    university=excluded.university,graduation_year=excluded.graduation_year,cadence=excluded.cadence,
                    send_time=excluded.send_time,timezone=excluded.timezone,min_score=excluded.min_score,
                    include_gaps=excluded.include_gaps,subscriptions_configured=excluded.subscriptions_configured""",
                    (user_id, university, year, cadence, send_time, zone, minimum, int(request.form.get("include_gaps") == "on"), subscriptions_configured))
                conn.execute("DELETE FROM company_subscriptions WHERE user_id=?", (user_id,))
                conn.executemany("INSERT INTO company_subscriptions(user_id,company_id,subscribed_at) VALUES(?,?,?)",
                                 [(user_id, company_id, utc_now().isoformat()) for company_id in company_ids])
                if matching_changed:
                    matching_tasks.enqueue(conn, user_id, 'preferences' if preferences != data['preferences'] else 'companies', utc_now())
        except ValueError as error:
            if checking_companies:
                data["company_error"] = str(error)
            else:
                data["message"] = str(error)
            return render("settings", data, 400)
        except sqlite3.IntegrityError:
            data["message"] = "The profile could not be saved. Check whether that email is already used."
            return render("settings", data, 409)
        flash("Profile, company choices, and preferences saved.")
        if not data["has_companies"] and data["has_resume"] and (company_ids or not subscriptions_configured):
            return redirect(url_for("jobs"))
        return redirect(url_for("settings_page"))

    @application.route("/resume", methods=["GET", "POST"])
    def resume():
        data = context()
        if data["user"]:
            conn = connection()
            data.update(store.resume_stats(conn, data["user"]["id"]))
            mark_time("resume_stats")
            data["versions"] = conn.execute("SELECT id,source_name,created_at FROM resume_versions WHERE user_id=? ORDER BY id DESC LIMIT 10", (data["user"]["id"],)).fetchall()
            # Settings support only UTC and Kolkata, which has no daylight saving.
            zone = {"UTC": timezone.utc, "Asia/Kolkata": timezone(timedelta(hours=5, minutes=30))}[data["settings"]["timezone"]]
            data["resume_updated_display"] = "Not recorded"
            if data["user"]["resume_updated_at"]:
                try:
                    updated_at = datetime.fromisoformat(data["user"]["resume_updated_at"])
                    if updated_at.tzinfo is None:
                        raise ValueError("Resume timestamp has no timezone")
                    data["resume_updated_display"] = updated_at.astimezone(zone).strftime("%d/%m/%Y at %I:%M %p")
                except (TypeError, ValueError):
                    application.logger.warning("Invalid resume update timestamp: user_id=%s", data["user"]["id"])
            versions = []
            for row in data["versions"]:
                version = dict(row)
                try:
                    uploaded_at = datetime.fromisoformat(version["created_at"])
                    if uploaded_at.tzinfo is None:
                        raise ValueError("Resume timestamp has no timezone")
                    version["uploaded_display"] = uploaded_at.astimezone(zone).strftime("%d/%m/%Y at %I:%M %p")
                except (TypeError, ValueError):
                    application.logger.warning("Invalid resume upload timestamp: version_id=%s", version["id"])
                    version["uploaded_display"] = "Not recorded"
                versions.append(version)
            data["versions"] = versions
        else:
            data["versions"] = []
        if request.method == "GET":
            return render("resume", data)
        if not data["user"]:
            return redirect(url_for("settings_page"))
        field = "consent"
        try:
            if request.form.get("consent") != "on":
                raise ValueError("Confirm local storage and use of your resume for matching")
            upload = request.files.get("resume_file")
            content, suffix = None, None
            if upload and upload.filename:
                field = "resume_file"
                text, content, suffix = resumes.read_upload(upload)
                source_name = secure_filename(upload.filename)[:200] or "Uploaded resume"
            else:
                field = "resume_text"
                text = resumes.validate_text(request.form.get("resume_text", ""))
                source_name = "Text editor"
            changed = resumes.save_version(conn, data["user"], text, source_name, utc_now(), uploads, content, suffix)
        except ValueError as error:
            data.update(error_field=field, field_error=str(error))
            return render("resume", data, 400)
        if not data["has_resume"]:
            flash("Resume saved. Review the extracted text on the Resume page.")
            if not data["has_companies"]:
                return redirect(url_for("settings_page", _anchor="companies"))
            return redirect(url_for("jobs"))
        flash("Resume saved. Because your resume changed, previous matches are temporarily hidden while they are rescored against your new resume. Updated matches will appear as automatic matching runs. Your previous scores are retained." if changed else "Resume is unchanged.")
        return redirect(url_for("resume"))

    @application.route("/applications", methods=["GET", "POST"])
    def applications():
        data = context()
        populate(data)
        data["statuses"] = store.STATUSES
        data["application_rows"] = []
        if not data["user"]:
            return render("applications", data)
        conn, user_id = connection(), data["user"]["id"]
        if request.method == "POST":
            try:
                with conn:
                    store.save_application(conn, user_id, request.form, utc_now())
            except ValueError as error:
                data["message"] = str(error)
                return render("applications", data, 400)
            flash("Application saved. Applying on the company's website is a separate action.")
            return redirect(url_for("applications"))
        rows = conn.execute("""SELECT a.*,s.fit_score FROM applications a
            LEFT JOIN scores s ON s.job_id=a.job_id AND s.user_id=a.user_id AND s.is_stale=0
            WHERE a.user_id=? ORDER BY a.updated_at DESC,a.id DESC LIMIT 200""", (user_id,)).fetchall()
        data["application_rows"] = [dict(row, url=store.safe_url(row["url"] or "")) for row in rows]
        return render("applications", data)

    @application.get('/admin/workflow-monitor')
    def workflow_monitor_page():
        if not g.account['is_admin']:
            return 'Administrator access required.',403
        data=context()
        try:
            args = filter_arguments(('workflow', 'stage', 'severity', 'sort'))
            workflow_id=store.integer(args.get('workflow','0'),0,9223372036854775807)
            page=store.integer(request.args.get('page','1'),1,1000000)
            before=store.integer(request.args.get('before','0'),0,9223372036854775807)
            stage=args.get('stage','all')
            severity=args.get('severity','all')
            sort=args.get('sort','scored')
            if sort not in ('scored','newest','oldest','fit','relevance'):
                raise ValueError('Invalid monitor sort')
            if stage not in ('all','scored','prepared','applied','review') or severity not in ('all','info','warning','error'):
                raise ValueError('Invalid monitor filter')
        except ValueError:
            return 'Choose valid workflow monitor filters.',400
        try:
            monitor=workflow_monitor.snapshot(connection(),g.user['id'],workflow_id,page=page,
                stage=stage,severity=severity,before=before,now=utc_now(),sort=sort)
        except LookupError:
            return 'Workflow not found.',404
        return render('workflow_monitor',dict(data,monitor=monitor))

    @application.get('/admin/workflow-monitor/groq-queue')
    def workflow_monitor_groq_queue():
        if not g.account['is_admin']:
            return 'Administrator access required.',403
        return workflow_monitor.groq_queue_counts(connection())

    @application.get('/admin/users')
    def admin_users_page():
        if not g.account['is_admin']:
            return render('admin_denied', context(), 403)
        return application.view_functions['admin.page'](page='users')

    @application.post("/admin/users/<int:user_id>/delete")
    def admin_delete_user(user_id):
        if not g.account["is_admin"]:
            return "Administrator access required.", 403
        target = connection().execute("SELECT email FROM users WHERE id=?", (user_id,)).fetchone()
        if target is None:
            flash("That account no longer exists.")
            return redirect(url_for("admin_users_page"))
        if user_id == g.user["id"]:
            flash("You cannot delete your own account from the admin user list.")
            return redirect(url_for("admin_users_page"))
        if request.form.get("confirm_email", "").strip().casefold() != target["email"].casefold():
            flash("Enter the account email exactly to confirm deletion.")
            return redirect(url_for("admin_users_page"))
        try:
            email = accounts.delete_user_data(connection(), user_id, uploads, actor_id=g.user['id'], now=utc_now())
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("admin_users_page"))
        except ExceptionGroup as error:
            application.logger.error("Admin deleted account but private file cleanup failed (%d failures)", len(error.exceptions))
            flash("The account was deleted, but some private files could not be cleared. Check the application logs.")
            return redirect(url_for("admin_users_page"))
        flash(f"Deleted the account for {email} and its personal data.")
        return redirect(url_for("admin.page", page='users'))

    @application.get("/analytics")
    def analytics():
        data = context()
        try:
            args = filter_arguments(('weeks',))
            weeks = store.integer(args.get("weeks", "8"), 1, 26)
        except ValueError as error:
            return render("analytics", dict(data, message=str(error)), 400)
        populate(data)
        data["weeks"] = weeks
        if data["user"]:
            data.update(store.summary(connection(), data["user"]["id"], utc_now(), weeks))
            data.update(tracker_analytics.snapshot(connection(), data['user']['id'], utc_now(), weeks))
        return render("analytics", data)

    @application.context_processor
    def account_navigation():
        user = getattr(g, 'user', None)
        return dict(is_account_admin=bool(getattr(g,"account",None) and g.account["is_admin"]),
                    has_tracker_items=bool(user and connection().execute(
                        "SELECT EXISTS(SELECT 1 FROM applications WHERE user_id=?)",
                        (user['id'],)).fetchone()[0]),
                    hosted=hosted,
                    cloud_schedule=bool(cloud_worker.worker_key()),
                    matching_status=matching_tasks.status(connection(), user['id']) if user else None)

    accounts.register_routes(application, connection, context, lambda: utc_now(), uploads)
    feedback.register_routes(application, connection, context, lambda: utc_now())
    scoring_feedback.register_routes(application, connection, lambda: utc_now())
    @application.route("/mcp", methods=["GET", "POST", "DELETE"])
    def mcp_endpoint():
        if hosted and not request.is_secure:
            return {"error": "HTTPS is required."}, 403
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        try:
            digest = accounts.token_digest(token) if scheme.lower() == "bearer" else None
        except ValueError:
            digest = None
        if digest is None or not connection().execute(
            """SELECT 1 FROM admin_mcp_tokens t JOIN accounts a ON a.user_id=t.user_id
               JOIN users u ON u.id=a.user_id
               WHERE t.token_hash=? AND t.session_version=a.session_version
                 AND a.is_admin=1 AND a.email_verified=1 AND u.active=1""",
            (digest,),
        ).fetchone():
            return {"error": "An active administrator MCP token is required."}, 401, {"WWW-Authenticate": "Bearer"}
        if request.method != "POST":
            return "", 405, {"Allow": "POST"}
        from backend import mcp_server

        if request.content_length is not None and request.content_length > mcp_server.MAX_HTTP_BODY:
            return {"error": "MCP request is too large."}, 413
        body = request.stream.read(mcp_server.MAX_HTTP_BODY + 1)
        if len(body) > mcp_server.MAX_HTTP_BODY:
            return {"error": "MCP request is too large."}, 413
        headers = {name: request.headers[name] for name in
                   ("Accept", "Content-Type", "MCP-Protocol-Version", "Origin") if name in request.headers}
        try:
            response = mcp_server.handle_http(database, origin, request.method, headers, body)
        except TimeoutError:
            application.logger.warning("MCP protocol request timed out")
            return {"error": "MCP request timed out."}, 504
        return application.response_class(response.content, status=response.status_code,
                                          content_type=response.headers.get("Content-Type"))

    admin.register_routes(application, connection, context, lambda: utc_now(), database, uploads)
    reach_out_billing.register_routes(application, connection, context, lambda: utc_now())
    from . import tips
    tips.register_routes(application, connection, context, lambda: utc_now(), live=hosted)
    reach_out_packs.register_routes(application, connection, lambda: utc_now(), use_pc=hosted)
    google_accounts.register_routes(application, connection, lambda: utc_now())
    cloud_worker.register_routes(application, connection, database)
    return application


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
