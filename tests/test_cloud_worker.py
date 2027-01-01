import os
import json
import smtplib
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import requests

from backend import (automatic_matching, cloud_worker, deterministic_scoring, groq_requirement_assessor,
                     local_embeddings, pipeline_skeleton as pipeline, role_titles, score_reports)
from backend.app import create_app
from scripts import job_text_cache, run_cloud_worker as runner
from scripts import watch_hosted_jobs as watcher
from tests import test_evaluation, test_web_flows

KEY = "cd" * 32  # Synthetic test credential only.
HEADERS = {"Authorization": "Bearer " + KEY}
NOW = datetime(2026, 10, 8, 2, 30, tzinfo=timezone.utc)


def title_profile(titles=None):
    families = ([(title, [title]) for title in titles] if titles is not None else [
        ('Software Engineering', ['Software Engineer', 'Software Engineer 1', 'Software Engineer 2']),
        ('Backend Development', ['Backend Developer']), ('Frontend Development', ['Frontend Developer']),
        ('Data Analysis', ['Data Analyst']), ('Quality Assurance', ['QA Engineer'])])
    return dict(status='ready', reason='Synthetic resume evidence', families=[
        dict(family=family, aliases=aliases, reason='Synthetic evidence', resume_line_ids=[1])
        for family, aliases in families])


class CloudEndpointTests(unittest.TestCase):
    def test_worker_lists_only_active_roster_feeds_and_the_yc_aggregate(self):
        from backend import ats_board_catalog

        self.conn.executemany("""INSERT INTO companies(name,ats_type,board_slug,career_source,active)
            VALUES(?,'lever',?,?,?)""", (
                ('Roster direct', 'fixture-roster-direct', 'adobe', 1),
                ('Archive only', 'fixture-archive-only', None, 1),
                ('Disabled roster', 'fixture-roster-disabled', None, 0),
                ('YC aggregate', 'fixture-roster-yc', 'yc', 1),
            ))
        self.conn.commit()
        with patch.object(ats_board_catalog, 'ROSTER_SOURCES', frozenset({'adobe', 'fixture-roster-disabled'})):
            response = self.call('companies?roster=1')
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json['roster'], True)
        self.assertEqual({row['name'] for row in response.json['companies']}, {'Roster direct', 'YC aggregate'})
        self.assertIn('Archive only', {row['name'] for row in self.call('companies').json['companies']})
        self.assertIsNotNone(self.conn.execute("SELECT 1 FROM companies WHERE board_slug='fixture-archive-only'").fetchone())

    def test_score_coverage_paginates_counts_and_requires_worker_authentication(self):
        with self.conn:
            self.conn.execute("UPDATE scores SET is_stale=0 WHERE job_id=1")
        with patch.object(cloud_worker, "SCORE_COVERAGE_PAGE_SIZE", 1):
            first = self.call("score-coverage")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.json, {
                "next": 1, "job_after": 1, "has_profile": True,
                "counts": {"marked_current": 1, "marked_stale": 0, "missing": 0},
            })
            second = self.call("score-coverage?after=1&job_after=1")
            self.assertEqual(second.json["counts"], {"marked_current": 0, "marked_stale": 1, "missing": 0})
            last = self.call("score-coverage?after=1&job_after=2")
            self.assertEqual(last.json["job_after"], 0)
        self.assertEqual(self.call("score-coverage?after=1").json, {"next": None})
        self.assertEqual(self.client.get("/internal/worker/score-coverage").status_code, 401)

    def test_scoring_contract_is_authenticated_and_matches_current_code(self):
        response = self.call('scoring-contract')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, deterministic_scoring.worker_contract())
        self.assertEqual(self.client.get('/internal/worker/scoring-contract').status_code, 401)

    def test_scoring_ack_requires_authentication_and_current_contract(self):
        self.assertEqual(self.client.get('/internal/worker/scoring-ack').status_code, 401)
        self.assertEqual(self.call('scoring-ack').json, {'acknowledged_at': None})
        self.assertEqual(self.call('scoring-ack', {'scorer': 'old'}).json, {'saved': False})
        self.assertEqual(self.call('scoring-ack').json, {'acknowledged_at': None})
        self.assertEqual(self.call('scoring-ack', deterministic_scoring.worker_contract()).json,
                         {'saved': True})
        stamp = datetime.fromisoformat(self.call('scoring-ack').json['acknowledged_at'])
        self.assertEqual(stamp.tzinfo, timezone.utc)

    def test_worker_contract_requires_every_component_before_scoring(self):
        expected = deterministic_scoring.worker_contract()
        client = MagicMock()
        client.call.return_value = expected
        runner.verify_scoring_contract(client)
        client.call.assert_called_once_with('scoring-contract')
        for key in expected:
            with self.subTest(component=key):
                client.call.return_value = dict(expected, **{key: 'incompatible'})
                with self.assertRaises(runner.ScoringContractMismatch):
                    runner.verify_scoring_contract(client)
        for value in (None, [], {}, dict(expected, unexpected='field')):
            with self.subTest(shape=type(value).__name__):
                client.call.return_value = value
                with self.assertRaises(runner.ScoringContractMismatch):
                    runner.verify_scoring_contract(client)

    def test_standard_board_reads_recover_transient_interruptions(self):
        company = dict(id=1, ats_type='greenhouse', board_slug='alpha')
        jobs = [dict(external_id='one', title='Engineer')]
        for error in (requests.ConnectionError(), requests.Timeout(), requests.exceptions.ChunkedEncodingError()):
            stop = threading.Event()
            with self.subTest(error=type(error).__name__), \
                    patch.object(pipeline, 'fetch_jobs_for_company', side_effect=[error, jobs]) as fetch, \
                    patch.object(runner.time, 'monotonic', return_value=0), \
                    patch.object(stop, 'wait', return_value=False) as waiting:
                self.assertEqual(runner._download_company(company, 1000, stop), jobs)
            self.assertEqual(fetch.call_count, 2)
            waiting.assert_called_once_with(1)

    def test_standard_board_recovery_is_bounded_and_preserves_validation_and_tls(self):
        company = dict(id=1, ats_type='greenhouse', board_slug='alpha')
        for error, count in ((requests.Timeout(), 3), (requests.exceptions.SSLError(), 1),
                             (requests.HTTPError(), 1), (ValueError('invalid feed'), 1)):
            stop = threading.Event()
            with self.subTest(error=type(error).__name__), \
                    patch.object(pipeline, 'fetch_jobs_for_company', side_effect=error) as fetch, \
                    patch.object(runner.time, 'monotonic', return_value=0), \
                    patch.object(stop, 'wait', return_value=False) as waiting:
                with self.assertRaises(type(error)):
                    runner._download_company(company, 1000, stop)
            self.assertEqual(fetch.call_count, count)
            self.assertEqual(waiting.call_count, count - 1)

    def test_standard_board_recovery_obeys_stop_and_deadline(self):
        company = dict(id=1, ats_type='greenhouse', board_slug='alpha')
        stop = threading.Event()
        with patch.object(pipeline, 'fetch_jobs_for_company', side_effect=requests.Timeout()) as fetch, \
                patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(stop, 'wait', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                runner._download_company(company, 1000, stop)
        fetch.assert_called_once()
        with patch.object(pipeline, 'fetch_jobs_for_company', side_effect=requests.Timeout()) as fetch, \
                patch.object(runner.time, 'monotonic', side_effect=[0, 0, 880]), \
                patch.object(stop, 'wait') as waiting:
            with self.assertRaises(requests.Timeout):
                runner._download_company(company, 1000, stop)
        fetch.assert_called_once()
        waiting.assert_not_called()

    def test_completed_queue_skips_scans_and_new_postings_reopen_work(self):
        from backend import matching_tasks
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
            self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
        with patch.object(pipeline, 'matching_work_batch') as scan:
            self.assertEqual(self.call('work').json['items'], [])
            scan.assert_not_called()
        with self.conn:
            matching_tasks.enqueue_company(self.conn, 1, NOW)
        with patch.object(pipeline, 'matching_work_batch', return_value=[]) as scan:
            self.call('work')
            scan.assert_called_once()

    def test_completed_queue_still_checks_a_missing_current_role_profile(self):
        from backend import matching_tasks
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
            self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
            self.conn.execute('DELETE FROM resume_role_titles WHERE user_id=1')
        with patch.object(pipeline, 'matching_work_batch', return_value=[self.conn.execute('SELECT * FROM jobs LIMIT 1').fetchone()]) as scan:
            self.assertIn('role_profile_required', self.call('work').json)
            scan.assert_called_once()

    def setUp(self):
        telemetry = patch.object(runner, "report_health")
        telemetry.start()
        self.addCleanup(telemetry.stop)
        test_web_flows.WebFlowTests.setUp(self)
        test_web_flows.WebFlowTests.seed_user(self)
        self.conn.execute("UPDATE scores SET is_stale=1")
        role_titles.save(self.conn, dict(id=1, resume_text='Python resume'), title_profile())
        self.conn.commit()
        env = patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY=KEY)
        env.start()
        self.addCleanup(env.stop)
        self.client = self.app.test_client()  # No browser session or CSRF token.
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.addCleanup(job_text_cache.configure, None)
        job_text_cache.configure(cache.name)

    def call(self, route, data=None):
        if data is None:
            response = self.client.get("/internal/worker/" + route, headers=HEADERS)
        else:
            response = self.client.post("/internal/worker/" + route, headers=HEADERS, json=data)
        self.addCleanup(response.close)
        self.addCleanup(response.request.input_stream.close)
        return response

    def test_funding_refresh_requires_worker_credentials_and_valid_input(self):
        with patch('backend.funding_discovery.ingest', return_value={'recorded': 2, 'linked': 1}) as refresh:
            unauthorized = self.client.post('/internal/worker/funding-refresh', json={})
            self.assertEqual(unauthorized.status_code, 401)
            self.assertEqual(self.call('funding-refresh', {'url': 'https://example.com'}).status_code, 400)
            refresh.assert_not_called()
            response = self.call('funding-refresh', {'entries': []})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json, {'recorded': 2, 'linked': 1})
            self.assertEqual(refresh.call_args.args[1], [])
            refresh.side_effect = RuntimeError('No funding feeds could be read')
            self.assertEqual(self.call('funding-refresh', {'entries': []}).status_code, 503)

    def test_rescore_boilerplate_only_requeues_exact_noise_items(self):
        self.conn.execute("UPDATE scores SET is_stale=0,missing_requirements=? WHERE job_id=1",
                          (json.dumps(["How", "Benefits", "AWS"]),))
        self.conn.execute("UPDATE scores SET is_stale=0,missing_requirements=? WHERE job_id=2",
                          (json.dumps(["Experience with How to debug"]),))
        self.conn.commit()

        response = self.call("rescore-boilerplate", {})

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["staled"], 1)
        self.assertEqual(response.json["users_queued"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT is_stale FROM scores WHERE user_id=1 AND job_id=1").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT is_stale FROM scores WHERE user_id=1 AND job_id=2").fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM matching_tasks WHERE user_id=1").fetchone()[0], "pending")

    def test_rescore_deterministic_marks_active_saved_scores_stale_and_queues_users(self):
        self.conn.execute("UPDATE scores SET is_stale=0")
        self.conn.commit()

        response = self.call("rescore-deterministic", {})

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["staled"], 2)
        self.assertEqual(response.json["users_queued"], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM scores WHERE user_id=1 AND is_stale=1").fetchone()[0], 2)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM matching_tasks WHERE user_id=1").fetchone()[0], "pending")

    def test_onboarding_reminder_is_due_once_for_incomplete_resume(self):
        self.conn.execute("UPDATE users SET resume_text='' WHERE id=1")
        self.conn.commit()
        with patch.object(cloud_worker.time, "time", return_value=1791513000), \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_account_email") as mail:
            response = self.call("email/onboarding-reminder", {})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json, {"done": False, "sent": True})
            self.assertEqual(self.call("email/onboarding-reminder", {}).json,
                             {"done": True, "sent": False})
        mail.assert_called_once()
        self.assertEqual(mail.call_args.args[:2], (
            "owner@example.test", "Finish setting up your Jobspresso account"))
        self.assertIn("Upload your resume from My Resume", mail.call_args.args[2])
        self.assertNotIn("Verify your email", mail.call_args.args[2])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM onboarding_reminders WHERE sent_at IS NOT NULL").fetchone()[0], 1)

    def test_pending_signup_reminder_explains_expired_code_and_resume(self):
        self.conn.execute("INSERT INTO account_tokens(token_hash,purpose,email,expires_at,created_at) "
                          "VALUES('synthetic','invite','new@example.test',1,1791426600)")
        self.conn.commit()
        with patch.object(cloud_worker.time, "time", return_value=1791513000), \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_account_email") as mail:
            response = self.call("email/onboarding-reminder", {})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(mail.call_args.args[0], "new@example.test")
        self.assertIn("request a new code", mail.call_args.args[2])
        self.assertIn("Upload your resume", mail.call_args.args[2])

    def test_uncertain_onboarding_reminder_is_reserved_and_pauses_email(self):
        self.conn.execute("UPDATE users SET resume_text='' WHERE id=1")
        self.conn.commit()
        with patch.object(cloud_worker.time, "time", return_value=1791513000), \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_account_email", side_effect=smtplib.SMTPServerDisconnected("private")) as mail:
            self.assertEqual(self.call("email/onboarding-reminder", {}).status_code, 503)
            self.assertEqual(self.call("email/onboarding-reminder", {}).status_code, 503)
        mail.assert_called_once()
        self.assertTrue((self.database.parent / "email_schedule.paused").exists())
        self.assertEqual(self.conn.execute("SELECT sent_at FROM onboarding_reminders").fetchone()[0], None)

    def test_groq_limits_validated_and_saved(self):
        payload=dict(key_slot=1,model='fixture',metrics=dict(limit_requests=1000,remaining_requests=990,reset_tokens='2026-11-02T12:00:00+00:00'))
        self.assertEqual(self.call('groq-limits',payload).status_code,200)
        self.assertEqual(self.conn.execute('SELECT model FROM groq_limits WHERE key_slot=1').fetchone()[0],'fixture')
        payload['metrics']['unexpected']='private'
        self.assertEqual(self.call('groq-limits',payload).status_code,400)
        payload['metrics']={'remaining_tokens':True}
        self.assertEqual(self.call('groq-limits',payload).status_code,400)
        payload['metrics']={'reset_tokens':'2026-11-02'}
        self.assertEqual(self.call('groq-limits',payload).status_code,400)

    def item(self):
        return self.call("work").json["items"][0]

    def score_data(self, item):
        return dict(user_id=item["user"]["id"], job_id=item["job"]["id"],
                    fingerprint=item["fingerprint"], result=test_evaluation.sample_result())

    def test_authentication_logs_reason_without_credential(self):
        cases = [
            ({}, "authorization_missing"),
            ({"Authorization": "Bearer wrong"}, "authorization_mismatch"),
        ]
        for headers, reason in cases:
            with self.subTest(reason=reason), self.assertLogs(self.app.logger, level="WARNING") as logs:
                response = self.client.get("/internal/worker/work", headers=headers)
            self.assertEqual(response.status_code, 401)
            self.assertIn("reason=" + reason, logs.output[0])
            self.assertNotIn(KEY, logs.output[0])
            self.assertNotIn("private", logs.output[0])
        self.client.set_cookie("synthetic", "private")
        with self.assertLogs(self.app.logger, level="WARNING") as logs:
            response = self.client.get("/internal/worker/work", headers=HEADERS)
        self.assertEqual(response.status_code, 401)
        self.assertIn("reason=cookie_present", logs.output[0])
        self.assertNotIn(KEY, logs.output[0])
        self.assertNotIn("private", logs.output[0])
        self.client.delete_cookie("synthetic")

    def test_requires_separate_auth_and_keeps_browser_csrf(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            self.assertEqual(self.client.get("/internal/worker/work", headers=headers).status_code, 401)
        with patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY=""):
            self.assertEqual(self.call("work").status_code, 401)
        self.client.set_cookie("session", "synthetic")
        self.assertEqual(self.call("work").status_code, 401)
        self.assertEqual(self.client.post("/settings", headers=HEADERS, json={}).status_code, 401)

    def test_verified_unavailable_posting_preserves_records_and_is_idempotent(self):
        self.conn.execute("UPDATE companies SET career_source='pwc' WHERE id=1")
        self.conn.execute("UPDATE jobs SET external_id='123WD',raw_json=? WHERE id=1",
                          (json.dumps(dict(career_source='pwc')),))
        self.conn.commit()
        item = next(entry for entry in self.call('work').json['items'] if entry['job']['id'] == 1)
        data = dict(user_id=1, job_id=1, fingerprint=item['fingerprint'], reason='pwc_detail_403_search_empty')
        counts = [self.conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                  for table in ('jobs', 'scores')]
        self.assertEqual(self.client.post('/internal/worker/job-unavailable', json=data).status_code, 401)
        self.assertEqual(self.call('job-unavailable', dict(data, reason='http_403')).status_code, 400)
        self.assertEqual(self.call('job-unavailable', dict(data, fingerprint='0' * 64)).status_code, 409)
        self.assertEqual(self.call('job-unavailable', data).json, dict(saved=True))
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=1').fetchone()[0], 0)
        self.assertNotIn(1, [entry['job']['id'] for entry in self.call('work').json['items']])
        self.assertEqual(self.call('job-unavailable', data).json, dict(saved=True, already_inactive=True))
        self.assertEqual(counts, [self.conn.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                                  for table in ('jobs', 'scores')])

    def test_verified_workday_google_and_http_410_retirement_preserve_history(self):
        cases = (
            ('postman', 'JR1000052', 'workday_detail_403_search_empty'),
            ('idfc', 'P-226902', 'official_detail_410'),
            ('google', '90108035430523590', 'google_detail_job_not_found'),
        )
        for source, external_id, reason in cases:
            with self.subTest(reason=reason):
                self.conn.execute('UPDATE jobs SET is_active=1,external_id=?,raw_json=? WHERE id=1',
                                  (external_id, json.dumps(dict(career_source=source))))
                self.conn.execute('UPDATE companies SET career_source=? WHERE id=1', (source,))
                self.conn.commit()
                item = next(entry for entry in self.call('work').json['items'] if entry['job']['id'] == 1)
                data = dict(user_id=1, job_id=1, fingerprint=item['fingerprint'], reason=reason)
                self.assertEqual(self.call('job-unavailable', data).json, dict(saved=True))
                self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=1').fetchone()[0], 0)

    def test_unavailability_rejects_unsupported_source_and_changed_inputs(self):
        item = self.item()
        data = dict(user_id=1, job_id=item['job']['id'], fingerprint=item['fingerprint'],
                    reason='pwc_detail_403_search_empty')
        self.assertEqual(self.call('job-unavailable', data).status_code, 400)
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=?', (data['job_id'],)).fetchone()[0], 1)
        self.conn.execute("UPDATE users SET resume_text='Changed resume' WHERE id=1")
        self.conn.commit()
        self.assertEqual(self.call('job-unavailable', data).status_code, 409)

    def test_official_gone_retires_catalog_posting_only_for_owned_board(self):
        url = 'https://jobs.smartrecruiters.com/Synthetic'
        with self.conn:
            self.conn.execute("""INSERT INTO ats_board_catalog
                (id,platform,company_name,url,company_id,source_sha256,imported_at)
                VALUES (1,'smartrecruiters','Synthetic',?,1,?,?)""", (url, '0'*64, NOW.isoformat()))
            self.conn.execute('UPDATE companies SET catalog_board_id=1 WHERE id=1')
        for owned in (False, True):
            with self.subTest(owned=owned):
                raw = json.dumps(dict(catalog_platform='smartrecruiters',
                                      catalog_board_url=url if owned else url + 'Other'))
                self.conn.execute('UPDATE jobs SET raw_json=? WHERE id=1', (raw,))
                self.conn.commit()
                item = next(entry for entry in self.call('work').json['items'] if entry['job']['id'] == 1)
                reply = self.call('job-unavailable', dict(user_id=1, job_id=1,
                    fingerprint=item['fingerprint'], reason='official_detail_410'))
                self.assertEqual(reply.status_code, 200 if owned else 400)
                self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=1').fetchone()[0],
                                 0 if owned else 1)

    def test_description_cooldown_preserves_posting_and_expires(self):
        item = self.item()
        job_id = item['job']['id']
        data = dict(user_id=1, job_id=job_id, fingerprint=item['fingerprint'], reason='incomplete')
        self.assertEqual(self.call('description-deferred', dict(data, fingerprint='0'*64)).status_code, 409)
        self.assertEqual(self.call('description-deferred', data).json, {'saved': True})
        self.assertNotIn(job_id, [entry['job']['id'] for entry in self.call('work').json['items']])
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=?', (job_id,)).fetchone()[0], 1)
        self.conn.execute("UPDATE job_description_cooldowns SET retry_at='2000-01-01T00:00:00+00:00'")
        self.conn.commit()
        self.assertIn(job_id, [entry['job']['id'] for entry in self.call('work').json['items']])

    def test_queue_prefers_stored_descriptions_and_keeps_deferred_work_pending(self):
        from backend import matching_tasks
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
            self.conn.execute("UPDATE jobs SET raw_json='{}' WHERE id=1")
            self.conn.execute("UPDATE jobs SET raw_json=? WHERE id=2",
                              (json.dumps({'content': 'Python projects and API development'}),))
        items = self.call('work').json['items']
        self.assertEqual([entry['job']['id'] for entry in items], [2, 1])
        self.assertEqual(self.call('score', self.score_data(items[0])).json, {'saved': True})
        pending = self.call('work').json['items'][0]
        self.assertEqual(self.call('description-deferred', dict(user_id=1, job_id=1,
            fingerprint=pending['fingerprint'], reason='transport')).json, {'saved': True})
        payload = self.call('work').json
        self.assertEqual(payload['items'], [])
        self.assertEqual(self.call('complete-empty', payload['empty_task']).json, {'completed': False})

    def test_work_is_private_filtered_and_paginated(self):
        payload = self.call("work").json
        self.assertEqual(payload["next"], 1)
        self.assertEqual(set(payload["items"][0]["user"]), {"id", "resume_text", "preferences_json"})
        for secret_field in ("password_hash", "email", "name", "session_version"):
            self.assertNotIn(secret_field, payload["items"][0]["user"])
        self.assertEqual(self.call("work?after=1").json, dict(items=[], next=None))
        self.assertEqual(self.call("work?after=-1").status_code, 400)

    def test_http_410_job_is_retired_and_next_candidate_can_be_scored(self):
        first = dict(user=dict(id=1, resume_text='Synthetic'), job=dict(id=1, company_id=1, raw_json='{}'),
                     company_name='Synthetic', fingerprint='0' * 64)
        second = dict(user=first['user'], job=dict(id=2, company_id=1, raw_json='{}'),
                      company_name='Synthetic', fingerprint='1' * 64)
        client, pool = MagicMock(), MagicMock()
        def hosted_call(route, data=None):
            if route == 'work?after=0':
                return dict(next=1, items=[first, second])
            if route == 'job-unavailable':
                return dict(saved=True)
            if route == 'score':
                return dict(saved=True)
            if route == 'work?after=1':
                return dict(next=None, items=[])
            self.fail('Unexpected hosted operation')
        client.call.side_effect = hosted_call
        gone = requests.Response()
        gone.status_code = 410
        failure = requests.HTTPError(response=gone)
        pool.score.return_value = {}
        with patch.object(runner.career_sources, 'prepare_job', side_effect=[failure, second['job']]), \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner._score_pending(client, 3000, pool), 0)
        unavailable = next(call.args[1] for call in client.call.call_args_list
                           if call.args[0] == 'job-unavailable')
        self.assertEqual(unavailable['reason'], 'official_detail_410')
        self.assertEqual(pool.score.call_count, 1)

    def test_first_match_queue_and_score_batch_preserve_validation(self):
        first=self.call('work?after=0&queue=first').json
        self.assertEqual(first['next'],1)
        self.assertTrue(first['items'])
        data=self.score_data(first['items'][0])
        self.assertEqual(self.call('score-batch',{'items':[data]*17}).status_code,400)
        items=[dict(data,result={}),dict(data,fingerprint='0'*64),data,data]
        response=self.call('score-batch',{'items':items}).json['results']
        self.assertEqual([r['status'] for r in response],[400,409,200,200])
        self.assertTrue(response[2]['saved'])
        self.assertTrue(response[3]['already_scored'])
        self.assertNotEqual(self.call('work?after=0&queue=first').json['next'],1)
        self.assertEqual(self.call('work?after=0&queue=backlog').json['next'],1)

    def test_local_queue_does_not_call_paid_models_and_batches_writes(self):
        client=MagicMock()
        def hosted(route,data=None):
            response=self.call(route,data)
            self.assertEqual(response.status_code,200)
            return response.json
        client.call.side_effect=hosted
        class Scorer:
            conn=self.conn
        with patch('requests.sessions.Session.request',side_effect=AssertionError('External network call')), \
                patch('backend.semantic_similarity.fuzzy_skill_matches',return_value=[]), \
                patch.object(runner.time,'monotonic',return_value=0), \
                patch.object(pipeline,'GROQ_API_KEY','unused-test-value'), \
                patch.object(runner,'GroqKeyPool',side_effect=AssertionError('Remote review')), \
                patch.object(role_titles,'generate_gemini',side_effect=AssertionError('Remote titles')):
            self.assertEqual(runner.score_pending_deterministic(client,2100,Scorer()),0)
        paths=[c.args[0] for c in client.call.call_args_list]
        self.assertEqual(paths[0],'work?after=0&queue=first')
        self.assertIn('work?after=0&queue=backlog',paths)
        self.assertIn('score-batch',paths)
        self.assertNotIn('score',paths)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scores WHERE is_stale=0').fetchone()[0],2)

    def test_score_validation_deduplication_and_changed_resume(self):
        data = self.score_data(self.item())
        self.assertEqual(self.call("score", dict(data, result={})).status_code, 400)
        self.assertEqual(self.call("score", data).json, {"saved": True})
        self.assertTrue(self.call("score", data).json["already_scored"])
        item = self.item()
        self.conn.execute("UPDATE users SET resume_text='Changed resume'")
        self.conn.commit()
        self.assertEqual(self.call("score", self.score_data(item)).status_code, 409)

    def test_score_save_does_not_scan_the_job_pool_under_its_write_lock(self):
        from backend import matching_tasks
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
        data = self.score_data(self.item())
        with patch.object(pipeline, 'matching_work_batch',
                          side_effect=AssertionError('Global eligibility scan inside score save')) as scan:
            self.assertEqual(self.call('score', data).json, {'saved': True})
        scan.assert_not_called()
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0],
                         'pending')
        self.assertEqual(self.conn.execute('SELECT is_stale FROM scores WHERE user_id=1 AND job_id=?',
                                          (data['job_id'],)).fetchone()[0], 0)

    def test_sqlite_failures_log_safe_codes_without_private_exception_text(self):
        data = self.score_data(self.item())
        for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_FULL):
            # The HTML error page sets a browser cookie; each worker case is stateless.
            self.client = self.app.test_client()
            error = sqlite3.OperationalError('private database details must not be logged')
            error.sqlite_errorcode = code
            with self.subTest(code=code), \
                    patch.object(pipeline, 'store_score', side_effect=error), \
                    self.assertLogs(self.app.logger.name, level='ERROR') as logs:
                response = self.call('score', data)
            self.assertEqual(response.status_code, 503)
            text = '\n'.join(logs.output)
            self.assertIn('sqlite_error_code=' + str(code), text)
            self.assertIn('endpoint=worker.score', text)
            self.assertNotIn('private database details', text)
            self.assertNotIn('private database details', response.get_data(as_text=True))

    def test_last_score_completes_through_the_existing_fenced_empty_acknowledgement(self):
        from backend import matching_tasks
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
        for item in self.call('work').json['items']:
            self.assertEqual(self.call('score', self.score_data(item)).json, {'saved': True})
        payload = self.call('work').json
        self.assertEqual(payload['items'], [])
        self.assertIn('empty_task', payload)
        self.assertEqual(self.call('complete-empty', payload['empty_task']).json, {'completed': True})
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0],
                         'complete')

    def test_deterministic_worker_score_is_validated_and_saved_separately(self):
        item = self.item()
        scorer = type("Scorer", (), {"conn": self.conn})()
        with patch("backend.career_sources.prepare_job", side_effect=lambda value: dict(value)), \
                patch("backend.semantic_similarity.section_similarity", return_value=0.72), \
                patch("backend.semantic_similarity.fuzzy_skill_matches", return_value=[]), \
                patch("backend.groq_requirement_assessor.assess", return_value={}):
            result = pipeline.score_job_deterministic(item["user"], item["job"], item["company_name"], scorer)
        response = self.call("score", dict(user_id=1, job_id=item["job"]["id"],
                                            fingerprint=item["fingerprint"], result=result))
        self.assertEqual(response.status_code, 200, response.json)
        saved = self.conn.execute("SELECT evaluation_json,deterministic_json,fit_score FROM scores WHERE job_id=? AND user_id=1",
                                  (item["job"]["id"],)).fetchone()
        self.assertIsNone(saved["evaluation_json"])
        self.assertEqual(json.loads(score_reports.decode(saved["deterministic_json"]))["score"], saved["fit_score"])

    def test_groq_requirement_assessment_uses_only_primary_and_secondary_keys(self):
        first = MagicMock()
        first.status_code = 401
        first.raise_for_status.side_effect = requests.HTTPError("unauthorized")
        second = MagicMock()
        second.status_code = 200
        second.json.return_value = {"choices": [{"message": {"content":
            '{"requirements":[{"id":0,"skill_terms":["identity platform development"]}]}'} }]}
        requirements = [{"text": "Experience building identity platforms", "priority": "must_have",
                         "skills": [], "unknown_skills": [], "minimum_years": None}]
        with patch.dict(os.environ, {"GROQ_API_KEY_2": "secondary", "GROQ_API_KEY_3": "never-use"}), \
                patch.object(groq_requirement_assessor.requests, "post", side_effect=[first, second]) as post:
            result = groq_requirement_assessor.assess(requirements, primary_key="primary")
        self.assertEqual(result, {requirements[0]["text"]: ["identity platform development"]})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args_list[0].kwargs["headers"]["Authorization"], "Bearer primary")
        self.assertEqual(post.call_args_list[1].kwargs["headers"]["Authorization"], "Bearer secondary")
        self.assertTrue(first.close.called)
        self.assertTrue(second.close.called)

    def test_groq_assisted_terms_are_validated_then_used_by_local_scoring(self):
        with self.assertRaises(ValueError):
            deterministic_scoring.score(
                "Skills\nPython", "Requirements\nPython required", 0.5,
                as_of_date=datetime(2026, 11, 13, tzinfo=timezone.utc).date(),
                requirement_assessments={"Python required": ["Python"]})
        result = deterministic_scoring.score(
            "Experience\nIdentity platform development",
            "Requirements\nExperience building Login-as-a-Service platforms", 0.5,
            as_of_date=datetime(2026, 11, 13, tzinfo=timezone.utc).date(),
            requirement_assessments={
                "Experience building Login-as-a-Service platforms": ["identity platform development"]})
        self.assertEqual(result["requirement_coverage"]["recognized"], 0)
        self.assertEqual(result["requirement_coverage"]["needs_review"],
                         ['Experience building Login-as-a-Service platforms'])
        self.assertEqual(result["missing_must_have"], [])

    def test_groq_assessor_rejects_unknown_clause_ids_and_bad_terms(self):
        for content in (
            '{"requirements":[{"id":1,"skill_terms":["skill"]}]}',
            '{"requirements":[{"id":0,"skill_terms":[""]}]}',
            '{"requirements":[{"id":0,"skill_terms":["skill"],"priority":"must_have"}]}',
        ):
            with self.subTest(content=content), self.assertRaises(ValueError):
                groq_requirement_assessor._parse_response(
                    {"choices": [{"message": {"content": content}}]}, [0])

    def test_successful_companies_filter_before_candidate_limit(self):
        original = self.conn.execute('SELECT * FROM jobs WHERE id=1').fetchone()
        for number in range(3, 9):
            self.conn.execute("""INSERT INTO jobs(company_id,external_id,title,url,location,raw_json,first_seen_at,last_seen_at)
                VALUES(1,?,?,?,?,?,?,?)""", (str(number), original['title'], original['url'],
                original['location'], original['raw_json'], original['first_seen_at'], original['last_seen_at']))
        self.conn.commit()
        # Put every failed-board candidate first to reproduce batch starvation.
        candidates = pipeline.filter_candidate_jobs(self.conn, dict(id=1, preferences_json='{}'))
        candidates.sort(key=lambda job: job['company_id'])
        with patch.object(pipeline, 'filter_candidate_jobs', return_value=candidates):
            self.assertEqual(len(self.call('work').json['items']), cloud_worker.MAX_WORK_ITEMS)
            payload = self.call('work?company_id=2').json
        self.assertEqual([item['job']['id'] for item in payload['items']], [2])
        self.assertEqual(payload['next'], 1)
        self.assertEqual(self.call('work?company_id=99').json, dict(items=[], next=1))
        self.assertEqual(len(self.call('work?company_id=1&company_id=2').json['items']), cloud_worker.MAX_WORK_ITEMS)
        for value in ('', '0', '-1', 'abc', '2147483648'):
            self.assertEqual(self.call('work?company_id=' + value).status_code, 400)
        oversized = 'work?' + '&'.join(['company_id=1'] * (cloud_worker.MAX_COMPANIES + 1))
        self.assertEqual(self.call(oversized).status_code, 400)

    def test_company_work_scopes_rows_before_preference_filtering(self):
        with patch.object(pipeline, 'filter_jobs_for_user', wraps=pipeline.filter_jobs_for_user) as filter_jobs:
            response = self.call('work?company_id=2')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['job']['id'] for item in response.json['items']], [2])
        self.assertTrue(filter_jobs.called)
        for call in filter_jobs.call_args_list:
            self.assertTrue(all(row['company_id'] == 2 for row in call.args[0]))

    def test_queued_job_selection_preserves_eligibility_and_title_priority(self):
        user = self.conn.execute("SELECT * FROM users WHERE id=1").fetchone()
        profile = role_titles.current(self.conn, user)
        filtering_user = role_titles.filtering_user(user, profile)
        original = pipeline.filter_candidate_jobs(self.conn, filtering_user)
        expected = [row['id'] for row in role_titles.select(original, profile)]
        self.assertTrue(expected)
        for limit in (1, cloud_worker.MAX_WORK_ITEMS):
            actual = pipeline.matching_work_batch(self.conn, user, profile, limit)
            self.assertEqual([row['id'] for row in actual], expected[:limit])
        self.assertTrue(pipeline.eligible_unscored_job(self.conn, filtering_user, expected[0]))
        self.conn.execute("UPDATE jobs SET is_active=0 WHERE id=?", (expected[0],))
        self.assertFalse(pipeline.eligible_unscored_job(self.conn, filtering_user, expected[0]))

    def test_score_rejects_unsubscribed_and_changed_posting(self):
        item = self.item()
        self.conn.execute("UPDATE jobs SET raw_json='{}' WHERE id=?", (item["job"]["id"],))
        self.conn.commit()
        self.assertEqual(self.call("score", self.score_data(item)).status_code, 409)
        item = self.call("work").json["items"][1]
        self.conn.execute("INSERT INTO user_settings(user_id,subscriptions_configured) VALUES(1,1)")
        self.conn.commit()
        self.assertEqual(self.call("score", self.score_data(item)).status_code, 409)

    def test_complete_snapshot_empty_snapshot_and_invalid_snapshot(self):
        company = self.call("companies").json["companies"][0]
        data = dict(company_id=1, fingerprint=company["fingerprint"], jobs=[dict(
            external_id="new", title="Software Engineer", url="https://example.test/apply",
            raw_json={"descriptionPlain": "Python"})])
        self.assertEqual(self.call("snapshot", data).json, {"saved": 1})
        self.assertEqual(self.conn.execute("SELECT is_active FROM jobs WHERE id=1").fetchone()[0], 0)
        self.assertEqual(self.call("snapshot", dict(data, jobs=[{}])).status_code, 400)
        self.assertEqual(self.call("snapshot", dict(data, jobs=[])).json, {"saved": 0})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM jobs WHERE company_id=1 AND is_active=1").fetchone()[0], 0)
        self.conn.execute("UPDATE companies SET board_slug='changed' WHERE id=1")
        self.conn.commit()
        self.assertEqual(self.call("snapshot", data).status_code, 409)

    def test_observed_mode_is_server_owned_and_empty_does_not_close(self):
        self.conn.execute("UPDATE companies SET career_source='wipro' WHERE id=1")
        self.conn.commit()
        company = self.call('companies').json['companies'][0]
        data = dict(company_id=1, fingerprint=company['fingerprint'], jobs=[])
        self.assertEqual(self.call('snapshot', dict(data, mode='snapshot')).status_code, 400)
        self.assertEqual(self.call('snapshot', dict(data, mode='observed')).json, {'saved': 0})
        self.assertEqual(self.call('snapshot', data).status_code, 200)
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=1').fetchone()[0], 1)
        posting = dict(external_id='observed', title='Engineer', url='https://example.test/apply', raw_json={})
        self.assertEqual(self.call('snapshot', dict(data, jobs=[posting, posting])).json, {'saved': 1})
        with self.assertLogs('backend.job_ingestion', level='WARNING'):
            self.assertEqual(self.call('snapshot', dict(data, jobs=[posting, dict(posting, title='Other')])).json, {'saved': 0})
        self.assertEqual(self.conn.execute("SELECT title FROM jobs WHERE external_id='observed'").fetchone()[0], 'Engineer')

    def test_bounded_and_invalid_input(self):
        for data in ({"after": True}, {"after": -1}, {"after": "0"}):
            self.assertEqual(self.call("email", data).status_code, 400)
        self.assertEqual(self.call("snapshot", {"company_id": True, "jobs": []}).status_code, 400)
        response = self.client.post("/internal/worker/score", headers=HEADERS,
                                    data=b"x" * (cloud_worker.MAX_BODY_BYTES + 1))
        self.assertEqual(response.status_code, 413)

    def test_send_acceptance_and_repeat_deduplication(self):
        self.conn.execute("UPDATE scores SET is_stale=0")
        self.conn.execute("UPDATE jobs SET last_seen_at=?", (NOW.isoformat(),))
        self.conn.commit()
        with patch.object(cloud_worker, "datetime") as clock, \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_email") as mail:
            clock.now.return_value = NOW
            clock.fromisoformat.side_effect = datetime.fromisoformat
            self.assertEqual(self.call("email", {"after": 0}).json, dict(next=1, sent=True))
            self.assertEqual(self.call("email", {"after": 0}).json, dict(next=1, sent=False))
            self.assertEqual(self.call("email", {"after": 1}).json, dict(next=None, sent=False))
        mail.assert_called_once()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sent_log").fetchone()[0], 2)
        self.assertFalse((self.database.parent / "email_schedule.paused").exists())

    def test_immediate_alerts_ignore_time_and_previous_digest_but_deduplicate(self):
        before = NOW.replace(hour=0)
        self.conn.execute("UPDATE scores SET is_stale=0")
        self.conn.execute("UPDATE jobs SET last_seen_at=?", (before.isoformat(),))
        self.conn.execute("INSERT INTO user_settings(user_id,cadence) VALUES(1,'weekly')")
        self.conn.execute("INSERT INTO sent_log(user_id,job_id,channel,sent_at) VALUES(1,1,'email',?)", (before.isoformat(),))
        self.conn.commit()
        with patch.object(cloud_worker, 'datetime') as clock, \
                patch.object(pipeline, 'validate_email_configuration'), \
                patch.object(pipeline, 'deliver_email') as mail:
            clock.now.return_value = before
            clock.fromisoformat.side_effect = datetime.fromisoformat
            self.assertFalse(self.call('email', dict(after=0)).json['sent'])
            self.assertTrue(self.call('email/immediate', dict(after=0)).json['sent'])
            self.assertFalse(self.call('email/immediate', dict(after=0)).json['sent'])
        mail.assert_called_once()
        self.assertEqual([row['job_id'] for row in mail.call_args.args[1]], [2])

    def test_immediate_alerts_preserve_off_stale_scores_and_pause(self):
        self.conn.execute("UPDATE jobs SET last_seen_at=?", (datetime.now(timezone.utc).isoformat(),))
        self.conn.execute("INSERT INTO user_settings(user_id,cadence) VALUES(1,'off')")
        self.conn.commit()
        with patch.object(pipeline, 'deliver_email') as mail:
            self.assertFalse(self.call('email/immediate', dict(after=0)).json['sent'])
            self.conn.execute("UPDATE user_settings SET cadence='daily'")
            self.conn.commit()
            self.assertFalse(self.call('email/immediate', dict(after=0)).json['sent'])
            self.conn.execute("UPDATE scores SET is_stale=0")
            self.conn.commit()
            marker = self.database.parent / 'email_schedule.paused'
            marker.write_text('Review required', encoding='utf-8')
            self.assertEqual(self.call('email/immediate', dict(after=0)).status_code, 503)
        mail.assert_not_called()

    def test_matches_only_immediate_email_never_sends_reminders(self):
        self.conn.execute("UPDATE jobs SET last_seen_at=?", (NOW.isoformat(),))
        self.conn.execute("INSERT INTO user_settings(user_id,cadence) VALUES(1,'weekly')")
        self.conn.commit()
        with patch.object(cloud_worker, "datetime") as clock, \
                patch.object(cloud_worker.match_reminders, "due", return_value=True) as reminder_due, \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_email") as mail:
            clock.now.return_value = NOW
            clock.fromisoformat.side_effect = datetime.fromisoformat
            self.assertFalse(self.call("email/matches", {"after": 0}).json["sent"])
            reminder_due.assert_not_called()
            self.conn.execute("UPDATE scores SET is_stale=0")
            self.conn.commit()
            self.assertTrue(self.call("email/matches", {"after": 0}).json["sent"])
            self.assertFalse(self.call("email/matches", {"after": 0}).json["sent"])
        mail.assert_called_once()

    def test_similarity_email_uses_local_threshold_and_hosted_sent_history(self):
        from backend import similarity

        self.conn.execute("INSERT INTO user_settings(user_id,cadence) VALUES(1,'weekly')")
        user = dict(self.conn.execute("SELECT * FROM users WHERE id=1").fetchone())
        for job_id in (1, 2):
            job = dict(self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
            description = pipeline.extract_job_description(job)
            cosine = 1.0 if job_id == 1 else -0.5
            result = similarity.result(cosine, user["resume_text"], description)
            self.conn.execute("""INSERT INTO local_similarity(user_id,job_id,resume_hash,job_hash,preferences_hash,
                model_revision,scoring_version,cosine,skill_overlap,rank_score,matched_skills,
                jd_skills_not_mentioned,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (1, job_id, similarity.text_hash(user["resume_text"]), similarity.job_hash(job),
                 similarity.text_hash(user["preferences_json"]), result["model_revision"], result["scoring_version"],
                 result["cosine"], result["skill_overlap"], result["rank_score"],
                 json.dumps(result["matched_skills"]), json.dumps(result["jd_skills_not_mentioned"]), NOW.isoformat()))
        self.conn.commit()
        with patch.object(cloud_worker.match_reminders, "due", return_value=True) as reminder_due, \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_account_email") as mail:
            self.assertTrue(self.call("email/similarity", {"after": 0}).json["sent"])
            self.assertFalse(self.call("email/similarity", {"after": 0}).json["sent"])
        reminder_due.assert_not_called()
        mail.assert_called_once()
        self.assertEqual(mail.call_args.args[0], "owner@example.test")
        self.assertIn("Local similarity:", mail.call_args.args[2])
        self.assertEqual([row[0] for row in self.conn.execute("SELECT job_id FROM sent_log ORDER BY job_id")], [1])

    def test_immediate_alerts_require_worker_authentication(self):
        self.assertEqual(self.client.post('/internal/worker/email/immediate', json=dict(after=0)).status_code, 401)
        self.assertEqual(self.call('email/immediate', dict(after=True)).status_code, 400)

    def test_uncertain_send_pauses_and_is_not_retried(self):
        self.conn.execute("UPDATE scores SET is_stale=0")
        self.conn.execute("UPDATE jobs SET last_seen_at=?", (datetime.now(timezone.utc).isoformat(),))
        self.conn.commit()
        with patch.object(cloud_worker, "fixed_schedule_due", return_value=True), \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_email", side_effect=smtplib.SMTPServerDisconnected("private")) as mail:
            self.assertEqual(self.call("email", {"after": 0}).status_code, 503)
            self.assertEqual(self.call("email", {"after": 0}).status_code, 503)
        mail.assert_called_once()
        self.assertTrue((self.database.parent / "email_schedule.paused").exists())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sent_log").fetchone()[0], 0)

    def test_fixed_time_off_weekly_and_legacy_time_preserved(self):
        self.conn.execute("INSERT INTO user_settings(user_id,cadence,send_time,timezone) VALUES(1,'daily','23:00','UTC')")
        self.conn.commit()
        self.assertFalse(cloud_worker.fixed_schedule_due(self.conn, 1, NOW.replace(hour=2, minute=29)))
        self.assertTrue(cloud_worker.fixed_schedule_due(self.conn, 1, NOW))
        self.conn.execute("UPDATE user_settings SET cadence='off'")
        self.assertFalse(cloud_worker.fixed_schedule_due(self.conn, 1, NOW))
        self.conn.execute("UPDATE user_settings SET cadence='weekly'")
        self.conn.execute("INSERT INTO sent_log(user_id,job_id,channel,sent_at) VALUES(1,1,'email','2026-10-02T02:30:00+00:00')")
        self.assertFalse(cloud_worker.fixed_schedule_due(self.conn, 1, NOW))
        self.assertTrue(cloud_worker.fixed_schedule_due(self.conn, 1, NOW.replace(day=9)))
        self.assertEqual(self.conn.execute("SELECT send_time FROM user_settings").fetchone()[0], "23:00")

    def test_cloud_key_stops_local_background_worker(self):
        with patch.object(automatic_matching, "MatchingService") as service:
            automatic_matching.ensure_started(self.database)
        service.assert_not_called()
        with patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY="invalid"):
            with self.assertRaises(ValueError):
                create_app(self.database, self.uploads)

    def test_full_remote_fetch_score_and_email_flow(self):
        client = MagicMock()
        def hosted_call(route, data=None):
            response = self.call(route, data)
            self.assertEqual(response.status_code, 200, response.json)
            return response.json
        client.call.side_effect = hosted_call
        def fetched(company):
            return [dict(external_id=str(company["id"]), title="Software Engineer",
                         url="https://example.test/apply", raw_json={"descriptionPlain": "Python"})]
        with patch.object(pipeline, "GROQ_API_KEY", "synthetic"), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=fetched), \
                patch.object(pipeline, "score_job_for_user", return_value=test_evaluation.sample_result()) as score, \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 2100), 0)
        self.assertEqual(score.call_count, 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM scores WHERE is_stale=0").fetchone()[0], 2)
        with patch.object(cloud_worker, "fixed_schedule_due", return_value=True), \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_email") as mail, \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.send_emails(client, 420), 0)
            self.assertEqual(runner.send_emails(client, 420), 0)
        mail.assert_called_once()

    def test_discovery_write_failure_does_not_stop_direct_feed_fetching(self):
        client = MagicMock()
        def hosted_call(route, data=None):
            response = self.call(route, data)
            self.assertEqual(response.status_code, 200, response.json)
            return response.json
        client.call.side_effect = hosted_call
        with patch.object(runner, 'configured_tavily_keys', return_value=('synthetic',)), \
                patch.object(runner, 'discover_roles', side_effect=runner.HostedOperationError(400)), \
                patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]) as fetch, \
                patch.object(runner.time, 'monotonic', return_value=0), \
                self.assertLogs(runner.logger, level='ERROR') as logs:
            self.assertEqual(runner._fetch_and_score(client, 3000, True, None, allow_partial=True), 0)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn('direct career sources will continue', '\n'.join(logs.output))

    def test_fetch_resumes_after_saved_company_and_resets_after_full_pass(self):
        companies = [dict(id=identifier, ats_type='greenhouse', board_slug='board-%s' % identifier,
                          fingerprint='fingerprint-%s' % identifier) for identifier in (1, 2, 3)]
        snapshots, progress = [], []
        client = MagicMock()

        def hosted_call(route, data=None):
            if route == 'companies':
                return {'companies': companies}
            snapshots.append(data['company_id'])
            return {'saved': True}

        client.call.side_effect = hosted_call
        with patch.object(runner, 'configured_tavily_keys', return_value=()), \
                patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]), \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner._fetch_and_score(
                client, 3000, True, None, allow_partial=True, start_after_company_id=1,
                progress_callback=progress.append), 0)
        self.assertEqual(snapshots, [2, 3, 1])
        self.assertEqual(progress, [2, 3, 1, None])

    def test_fetch_budget_keeps_success_and_cursor_for_next_pass(self):
        companies = [dict(id=identifier, ats_type='greenhouse', board_slug='board-%s' % identifier,
                          fingerprint='fingerprint-%s' % identifier) for identifier in (1, 2)]
        snapshots, progress = [], []
        client = MagicMock()
        client.call.side_effect = lambda route, data=None: (
            {'companies': companies} if route == 'companies' else snapshots.append(data['company_id']))
        first_download = MagicMock()
        first_download.result.return_value = []
        second_download = MagicMock()
        second_download.result.return_value = []
        from contextlib import nullcontext
        with patch.object(runner, 'configured_tavily_keys', return_value=()), \
                patch.object(runner, 'parallel_downloads',
                             return_value=nullcontext(iter(((companies[0], first_download),
                                                            (companies[1], second_download))))), \
                patch.object(runner.time, 'monotonic', side_effect=(0, 0, 1000)):
            self.assertEqual(runner._fetch_and_score(
                client, 1000, True, None, allow_partial=True, progress_callback=progress.append), 0)
        self.assertEqual(snapshots, [1])
        self.assertEqual(progress, [1])

    def test_deterministic_provider_scores_hosted_jobs_without_groq(self):
        client = MagicMock()
        def hosted_call(route, data=None):
            response = self.call(route, data)
            self.assertEqual(response.status_code, 200, response.json)
            return response.json
        client.call.side_effect = hosted_call
        class LocalScorer:
            conn = self.conn
            def close(inner):
                inner.closed = True
        # Download threads must not access the main thread's SQLite fixture connection.
        fixture_rows = {}
        for row in self.conn.execute('SELECT * FROM jobs ORDER BY id'):
            fixture_rows.setdefault(row['company_id'], dict(row))
        def fetched(company):
            row = fixture_rows[company['id']]
            return [dict(external_id=row["external_id"], title=row["title"], location=row["location"],
                         url=row["url"], raw_json=json.loads(row["raw_json"]))]
        with patch.object(local_embeddings, "LocalScorer", return_value=LocalScorer()), \
                patch.object(pipeline, "GROQ_API_KEY", ""), \
                patch.dict(os.environ, GROQ_API_KEY_2=""), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=fetched), \
                patch("backend.career_sources.prepare_job", side_effect=lambda value, *args: dict(value)), \
                patch("backend.semantic_similarity.section_similarity", return_value=0.72), \
                patch("backend.semantic_similarity.fuzzy_skill_matches", return_value=[]), \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 2100, provider="deterministic"), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM scores WHERE is_stale=0 AND deterministic_json IS NOT NULL").fetchone()[0], 2)
        self.assertFalse(any("groq" in str(call.args[0]) for call in client.call.call_args_list))

    def test_failed_refresh_excluded_from_email(self):
        self.conn.execute("UPDATE scores SET is_stale=0")
        self.conn.execute("UPDATE jobs SET last_seen_at=? WHERE company_id=1", (NOW.isoformat(),))
        self.conn.commit()
        with patch.object(cloud_worker, "datetime") as clock, \
                patch.object(pipeline, "validate_email_configuration"), \
                patch.object(pipeline, "deliver_email") as mail:
            clock.now.return_value = NOW
            self.assertTrue(self.call("email", {"after": 0}).json["sent"])
        self.assertEqual([match["job_id"] for match in mail.call_args.args[1]], [1])

    def test_partial_refresh_scores_healthy_board_and_preserves_old_jobs(self):
        original = dict(self.conn.execute('SELECT * FROM jobs WHERE id=1').fetchone())
        for number in range(3, 9):
            self.conn.execute("""INSERT INTO jobs(company_id,external_id,title,url,raw_json,first_seen_at,last_seen_at)
                VALUES(1,?,?,?,?,'2026-10-01T00:00:00+00:00','2026-10-01T00:00:00+00:00')""",
                (str(number), 'Software Engineer', original['url'], original['raw_json']))
        self.conn.commit()
        client = MagicMock()
        def hosted_call(route, data=None):
            response = self.call(route, data)
            self.assertEqual(response.status_code, 200, response.json)
            return response.json
        client.call.side_effect = hosted_call
        candidate_filter = pipeline.filter_candidate_jobs
        def ordered_candidates(conn, user):
            return sorted(candidate_filter(conn, user), key=lambda job: job['company_id'])
        healthy = dict(external_id='2', title='Software Engineer', url='https://example.test/apply',
                       raw_json=dict(descriptionPlain='Python'))
        def download(company):
            if company['id'] == 1:
                raise requests.Timeout()
            return [healthy]
        with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                patch.object(pipeline, 'fetch_jobs_for_company', side_effect=download), \
                patch.object(runner.time, 'sleep'), \
                patch.object(pipeline, 'filter_candidate_jobs', side_effect=ordered_candidates), \
                patch.object(pipeline, 'score_job_for_user', return_value=test_evaluation.sample_result()) as score, \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        score.assert_called_once()
        self.assertEqual(score.call_args.args[1]['company_id'], 2)
        self.assertEqual(dict(self.conn.execute('SELECT * FROM jobs WHERE id=1').fetchone()), original)
        self.assertEqual(self.conn.execute('SELECT is_stale FROM scores WHERE job_id=1').fetchone()[0], 1)
        with patch.object(cloud_worker, 'fixed_schedule_due', return_value=True), \
                patch.object(pipeline, 'validate_email_configuration'), \
                patch.object(pipeline, 'deliver_email') as mail:
            self.assertTrue(self.call('email', dict(after=0)).json['sent'])
        self.assertEqual([match['job_id'] for match in mail.call_args.args[1]], [2])

    def test_lock_contention_and_invalid_evidence_do_not_write(self):
        data = self.score_data(self.item())
        data["result"]["matched_requirements"] = [dict(requirement="Python", jd_evidence="Invented", resume_evidence="Python")]
        self.assertEqual(self.call("score", data).status_code, 400)
        with cloud_worker.run_pipeline.exclusive_cycle(self.database.parent / "pipeline.lock"):
            self.assertEqual(self.call("score", data).status_code, 503)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM scores WHERE is_stale=0").fetchone()[0], 0)

    def test_fixed_schedule_is_visible_in_settings(self):
        with self.client.session_transaction() as session:
            session["user_id"], session["session_version"] = 1, 0
        response = self.client.get("/settings")
        self.assertIn(b"8:00 AM India time", response.data)
        self.assertNotIn(b'type="time"', response.data)

    def test_career_description_fingerprint_validation_and_preserved_snapshot(self):
        raw = dict(career_source='hotstar', listing_version='synthetic-version')
        self.conn.execute("UPDATE companies SET career_source='hotstar' WHERE id=1")
        self.conn.execute('UPDATE jobs SET raw_json=? WHERE id=1', (json.dumps(raw),))
        self.conn.commit()
        # Ranking can put a described job ahead of this unresolved career posting.
        item = next(item for item in self.call('work').json['items'] if item['job']['id'] == 1)
        data = dict(user_id=1, job_id=item['job']['id'], fingerprint=item['fingerprint'],
                    description='<p>Python and SQL; complete JD tail.</p>',
                    title=item['job']['title'], location=item['job']['location'])
        self.assertEqual(self.call('description', dict(data, description='')).status_code, 400)
        prepared = self.call('description', data)
        self.assertEqual(prepared.status_code, 200)
        self.assertTrue(prepared.json['eligible'])
        self.assertEqual(self.call('score', self.score_data(item)).status_code, 409)
        updated = dict(item, job=prepared.json['job'], fingerprint=prepared.json['fingerprint'])
        self.assertNotIn('complete JD tail', self.conn.execute('SELECT raw_json FROM jobs WHERE id=1').fetchone()[0])
        self.assertEqual(self.call('score', self.score_data(updated)).status_code, 400)
        self.assertEqual(self.call('score', dict(self.score_data(updated),
                         text_parts={'descriptionHtml': '<p>Python and SQL; other text.</p>'})).status_code, 400)
        self.assertEqual(self.call('score', dict(self.score_data(updated),
                         text_parts={'descriptionHtml': data['description']})).json, {'saved': True})
        snapshot = [dict(external_id=item['job']['external_id'], title=item['job']['title'],
                         location=item['job']['location'], department=item['job']['department'],
                         url=item['job']['url'], raw_json=raw)]
        pipeline.upsert_jobs(self.conn, 1, snapshot)
        stored = self.conn.execute('SELECT raw_json FROM jobs WHERE id=1').fetchone()[0]
        self.assertIn('text_digest', stored)
        self.assertEqual(self.conn.execute('SELECT is_stale FROM scores WHERE user_id=1 AND job_id=1').fetchone()[0], 0)
        snapshot[0]['raw_json'] = dict(raw, listing_version='changed-version')
        pipeline.upsert_jobs(self.conn, 1, snapshot)
        self.assertEqual(self.conn.execute('SELECT is_stale FROM scores WHERE user_id=1 AND job_id=1').fetchone()[0], 1)

    def test_career_description_rejects_legacy_job_and_rechecks_location(self):
        item = self.item()
        data = dict(user_id=1, job_id=item['job']['id'], fingerprint=item['fingerprint'],
                    description='<p>Python</p>', title=item['job']['title'], location='Remote')
        self.assertEqual(self.call('description', data).status_code, 400)
        self.conn.execute("UPDATE companies SET career_source='hotstar' WHERE id=1")
        self.conn.execute('UPDATE jobs SET raw_json=? WHERE id=1', (json.dumps(dict(career_source='hotstar')),))
        self.conn.execute('UPDATE users SET preferences_json=? WHERE id=1', (json.dumps(dict(locations=['Delhi'])),))
        self.conn.commit()
        self.conn.execute('UPDATE jobs SET location=NULL WHERE id=1')
        self.conn.commit()
        item = self.item()
        data.update(fingerprint=item['fingerprint'], location='Mumbai')
        response = self.call('description', data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json['eligible'])

    def test_admin_catalog_includes_unavailable_companies_but_rejects_subscription(self):
        self.conn.execute("INSERT INTO companies(name,ats_type,board_slug,career_source,active) VALUES('ICICI Bank','greenhouse','career-site-icici','icici',0)")
        identifier = self.conn.execute("SELECT id FROM companies WHERE career_source='icici'").fetchone()[0]
        self.conn.execute("UPDATE accounts SET is_admin=1 WHERE user_id=1")
        self.conn.commit()
        with self.client.session_transaction() as session:
            session['user_id'], session['session_version'] = 1, 0
        response = self.client.get('/settings')
        self.assertIn(b'ICICI Bank', response.data)
        self.assertIn(b'Automatic fetching unavailable', response.data)
        self.assertEqual(test_web_flows.WebFlowTests.post(self, '/settings',
            test_web_flows.WebFlowTests.settings_data(self, companies=[str(identifier)])).status_code, 400)


class CloudRunnerTests(unittest.TestCase):
    def test_score_batches_split_and_validate_every_acknowledgement(self):
        client=MagicMock()
        items=[dict(user_id=1,job_id=i,result={'evidence':'x'*200}) for i in (1,2)]
        client.call.side_effect=[dict(results=[dict(user_id=1,job_id=1,status=200,saved=True)]),
                                 dict(results=[dict(user_id=1,job_id=2,status=409)])]
        with patch.object(runner,'MAX_BODY_BYTES',350):
            self.assertEqual(runner.save_score_batch(client,items),1)
        self.assertEqual(client.call.call_count,2)
        client.call.side_effect=None
        for reply in ([],[dict(user_id=1,job_id=3,status=200,saved=True)]):
            client.call.return_value=dict(results=reply)
            with self.assertRaises(ValueError):
                runner.save_score_batch(client,items[:1])

    def test_score_save_requires_explicit_write_acknowledgement(self):
        client = MagicMock()
        item = dict(user=dict(id=1), job=dict(id=2), fingerprint='0' * 64)
        client.call.return_value = dict(saved=False, already_scored=True)
        self.assertFalse(runner.save_score_result(client, item, {}))
        client.call.return_value = dict(saved=True)
        self.assertTrue(runner.save_score_result(client, item, {}))
        client.call.return_value = {}
        with self.assertRaises(ValueError):
            runner.save_score_result(client, item, {})

    def test_large_complete_feed_uses_additive_batches(self):
        company = dict(id=1, name='Synthetic', ats_type='lever', board_slug='synthetic', fingerprint='0' * 64)
        jobs = [dict(external_id=str(i), title='Engineer', raw_json={}) for i in range(3)]
        client = MagicMock()
        client.call.side_effect = lambda route, data=None: ({'companies': [company]} if route == 'companies' else {'saved': len(data['jobs'])})
        with patch.object(pipeline, 'fetch_jobs_for_company', return_value=jobs), \
                patch.object(runner, 'MAX_JOBS', 2), \
                patch.object(runner, 'configured_tavily_keys', return_value=()), \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 420, fetch_only=True), 0)
        writes = [call for call in client.call.call_args_list if call.args[0] != 'companies']
        self.assertEqual([call.args[0] for call in writes], ['observations', 'observations'])
        self.assertEqual([len(call.args[1]['jobs']) for call in writes], [2, 1])
        self.assertTrue(all(call.args[1]['mode'] == 'observed' for call in writes))

    def setUp(self):
        telemetry = patch.object(runner, 'report_health')
        telemetry.start()
        self.addCleanup(telemetry.stop)
        # Legacy runner cases isolate board/scoring behavior; history is covered separately.
        reporter = patch.object(runner.GroqKeyPool, 'publish', autospec=True)
        reporter.start()
        self.addCleanup(reporter.stop)
        env = patch.dict(os.environ, GROQ_API_KEY_2='', GROQ_API_KEY_3='', GROQ_API_KEY_4='',
                         GROQ_API_KEY_5='', GROQ_API_KEY_6='', GROQ_API_KEY_7='')
        env.start()
        self.addCleanup(env.stop)

    def test_groq_503_stops_without_key_switch_or_retry(self):
        response = requests.Response()
        response.status_code = 503
        client = MagicMock()
        with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'):
            pool = runner.GroqKeyPool(client, 2100)
        with patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(pipeline, 'score_job_for_user', side_effect=requests.HTTPError(response=response)) as score:
            with self.assertRaises(requests.HTTPError):
                pool.score(dict(id=1), dict(id=1), 'Synthetic')
        score.assert_called_once()
        self.assertEqual(pool.states[0], 'failed')

    def test_unavailable_posting_continues_only_after_acknowledgement_or_stale_inputs(self):
        for reply, continues in ((dict(saved=True), True), (runner.HostedInputsChanged('stale'), True),
                                 (dict(saved=False), False), (requests.Timeout('private'), False)):
            with self.subTest(reply=type(reply).__name__):
                items = [dict(user=dict(id=1, resume_text='Synthetic'), job=dict(id=number, company_id=1, raw_json='{}'),
                              company_name='Synthetic', fingerprint='0' * 64) for number in (1, 2)]
                client, pool = MagicMock(), MagicMock()
                client.call.side_effect = [dict(next=1, items=items), reply, dict(saved=True), dict(next=None, items=[])]
                with patch.object(runner.career_sources, 'prepare_job', side_effect=[
                        runner.career_sources.CareerJobUnavailable('withdrawn'), items[1]['job']]), \
                        patch.object(runner.time, 'monotonic', return_value=0):
                    self.assertEqual(runner._score_pending(client, 3000, pool), 0 if continues else 1)
                self.assertEqual(pool.score.call_count, int(continues))
                self.assertEqual(sum(call.args[0] == 'job-unavailable' for call in client.call.call_args_list), 1)

    def test_scoring_failures_continue_only_for_candidate_rejections(self):
        cases = [(status, status in runner.CANDIDATE_HTTP_STATUSES)
                 for status in (400, 413, 422, 401, 403, 404, 429, 500, 503)]
        cases.extend((error, isinstance(error, (ValueError, KeyError, TypeError))) for error in (
            ValueError('private evaluation'), KeyError('private field'), TypeError('private type'),
            RuntimeError('private configuration'), requests.Timeout('private timeout'),
            requests.ConnectionError('private network'), requests.HTTPError('private missing response')))
        for failure, continues in cases:
            with self.subTest(failure=type(failure).__name__ if isinstance(failure, Exception) else failure):
                error = failure
                if isinstance(failure, int):
                    response = requests.Response()
                    response.status_code = failure
                    response._content = b'private response body'
                    response.headers['Retry-After'] = 'private header'
                    error = requests.HTTPError('private credentials', response=response)
                company = dict(id=1, name='Synthetic', ats_type='lever', board_slug='synthetic', fingerprint='0' * 64)
                items = [dict(user=dict(id=user_id, resume_text='private resume'),
                              job=dict(id=number, company_id=1, raw_json='{}'),
                              company_name='Synthetic', fingerprint='0' * 64)
                         for number, user_id in ((1, 1), (2, 1), (3, 1), (4, 2))]
                saved = []
                client = MagicMock()
                def hosted_call(route, data=None):
                    if route == 'companies':
                        return dict(companies=[company])
                    if route == 'snapshot':
                        return dict(saved=0)
                    if route.startswith('work?after=0&'):
                        return dict(next=1, items=items[:3])
                    if route.startswith('work?after=1&'):
                        return dict(next=2, items=items[3:])
                    if route.startswith('work?after=2&'):
                        return dict(next=None, items=[])
                    if route == 'score':
                        saved.append(data['job_id'])
                        return dict(saved=True)
                    self.fail('Unexpected hosted operation')
                client.call.side_effect = hosted_call
                with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                        patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]), \
                        patch.object(pipeline, 'score_job_for_user', side_effect=[{}, error, {}, {}]) as score, \
                        patch.object(runner.time, 'monotonic', return_value=0), \
                        self.assertLogs(runner.logger, level='INFO') as logs:
                    self.assertEqual(runner.fetch_and_score(client, 2100), 1)
                self.assertEqual(score.call_count, 4 if continues else 2)
                self.assertEqual(saved, [1, 3, 4] if continues else [1])
                output = ' '.join(logs.output)
                self.assertIn('user_id=1 job_id=2 stage=evaluation error=' + type(error).__name__, output)
                self.assertIn('http_status=' + (str(failure) if isinstance(failure, int) else 'unavailable'), output)
                self.assertIn('candidate deferred; continuing' if continues else 'remaining work deferred', output)
                if continues:
                    self.assertIn('scores_saved=3 candidates_failed=1 partial_failure=True', output)
                self.assertNotIn('private', output)

    def test_uncertain_score_save_stops_without_retry_or_further_evaluation(self):
        for error in (requests.Timeout('private write'), ValueError('private response'),
                      runner.HostedOperationError(503)):
            with self.subTest(error=type(error).__name__):
                company = dict(id=1, name='Synthetic', ats_type='lever', board_slug='synthetic', fingerprint='0' * 64)
                items = [dict(user=dict(id=1, resume_text='Python'),
                              job=dict(id=number, company_id=1, raw_json='{}'),
                              company_name='Synthetic', fingerprint='0' * 64) for number in (1, 2)]
                client = MagicMock()
                client.call.side_effect = [dict(companies=[company]), dict(saved=0), dict(next=1, items=items), error]
                with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                        patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]), \
                        patch.object(pipeline, 'score_job_for_user', return_value={}) as score, \
                        patch.object(runner.time, 'monotonic', return_value=0), \
                        self.assertLogs(runner.logger, level='ERROR') as logs:
                    self.assertEqual(runner.fetch_and_score(client, 2100), 1)
                score.assert_called_once()
                self.assertEqual(client.call.call_count, 4)
                self.assertIn('user_id=1 job_id=1 stage=save', ' '.join(logs.output))
                if isinstance(error, runner.HostedOperationError):
                    self.assertIn('http_status=503', ' '.join(logs.output))
                self.assertNotIn('private', ' '.join(logs.output))

    def test_23_boards_score_only_successful_snapshots_and_preserve_failure_status(self):
        for failed_ids in (set(), {1, 2}, set(range(1, 24))):
            with self.subTest(failed_ids=failed_ids):
                companies = [dict(id=number, name='Synthetic', ats_type='lever',
                                  board_slug='synthetic', fingerprint='0' * 64) for number in range(1, 24)]
                saved, evaluated, requested = [], [], []
                client = MagicMock()
                def hosted_call(route, data=None):
                    if route == 'companies':
                        return dict(companies=companies)
                    if route == 'snapshot':
                        saved.append(data['company_id'])
                        return dict(saved=0)
                    if route.startswith('work?'):
                        from urllib.parse import parse_qs
                        query = parse_qs(route.split('?', 1)[1])
                        allowed = {int(value) for value in query['company_id']}
                        requested.append(allowed)
                        after = int(query['after'][0])
                        if after == 23:
                            return dict(items=[], next=None)
                        number = after + 1
                        items = [dict(user=dict(id=number, resume_text='Python'),
                            job=dict(id=number, company_id=number, raw_json='{}'),
                            company_name='Synthetic', fingerprint='0' * 64)] if number in allowed else []
                        return dict(items=items, next=number)
                    if route == 'score':
                        evaluated.append(data['job_id'])
                        return dict(saved=True)
                    self.fail('Unexpected hosted operation')
                client.call.side_effect = hosted_call
                def fetch(company):
                    if company['id'] in failed_ids:
                        raise requests.Timeout()
                    return []
                with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                        patch.object(pipeline, 'fetch_jobs_for_company', side_effect=fetch), \
                        patch.object(pipeline, 'score_job_for_user', return_value={}) as score, \
                        patch.object(runner.time, 'monotonic', return_value=0):
                    if len(failed_ids) == 23:
                        with self.assertRaises(RuntimeError):
                            runner.fetch_and_score(client, 2100)
                        score.assert_not_called()
                        self.assertEqual(requested, [])
                    else:
                        self.assertEqual(runner.fetch_and_score(client, 2100), int(bool(failed_ids)))
                        self.assertEqual(set(evaluated), set(range(1, 24)) - failed_ids)
                        self.assertTrue(all(allowed == set(saved) for allowed in requested))
                self.assertEqual(set(saved), set(range(1, 24)) - failed_ids)

    def test_evaluation_budget_defers_candidates_without_saving_them(self):
        client = MagicMock()
        saved = []
        def hosted_call(route, data=None):
            if route == 'companies':
                return dict(companies=[dict(id=1, name='Synthetic', ats_type='lever',
                    board_slug='synthetic', fingerprint='0' * 64)])
            if route == 'snapshot':
                return dict(saved=0)
            if route.startswith('work?'):
                after = int(route.split('after=')[1].split('&')[0])
                user_id = after + 1
                return dict(next=user_id, items=[dict(user=dict(id=user_id, resume_text='Python'),
                    job=dict(id=after * 5 + number, company_id=1, raw_json='{}'),
                    company_name='Synthetic', fingerprint='0' * 64) for number in range(1, 6)])
            if route == 'score':
                saved.append(data['job_id'])
                return dict(saved=True)
            self.fail('Unexpected hosted operation')
        client.call.side_effect = hosted_call
        with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]), \
                patch.object(pipeline, 'score_job_for_user', return_value={}) as score, \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        self.assertEqual(score.call_count, runner.MAX_SCORES)
        self.assertEqual(saved, list(range(1, 101)))

    def test_description_response_identity_is_checked_before_groq(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                client = MagicMock()
                company = dict(id=1, name='Synthetic', ats_type='greenhouse', board_slug='career-site-hotstar',
                               career_source='hotstar', fingerprint='0' * 64)
                job = dict(id=1, company_id=1, title='Analyst', location='India', raw_json='{}')
                prepared = dict(job, raw_json=json.dumps(dict(career_source='hotstar', descriptionHtml='Python')))
                item = dict(user=dict(id=1, resume_text='Python'), job=job, company_name='Synthetic', fingerprint='0' * 64)
                reply = dict(eligible=True, job=dict(prepared, id=99 if changed else 1), fingerprint='1' * 64)
                client.call.side_effect = [dict(companies=[company]), dict(saved=0), dict(items=[item], next=1),
                                          reply, dict(saved=True), dict(items=[], next=None)]
                with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                        patch.object(runner.time, 'monotonic', return_value=0), \
                        patch.object(runner.career_sources, 'fetch', return_value=[]), \
                        patch.object(runner.career_sources, 'prepare_job', return_value=prepared), \
                        patch.object(pipeline, 'score_job_for_user', return_value={}) as score:
                    self.assertEqual(runner.fetch_and_score(client, 2100), int(changed))
                if changed:
                    score.assert_not_called()
                else:
                    score.assert_called_once()
                    self.assertEqual(client.call.call_args_list[-2].args[1]['fingerprint'], '1' * 64)

    def test_description_failure_does_not_prevent_other_candidates_from_scoring(self):
        client = MagicMock()
        company = dict(id=1, name='Synthetic', ats_type='lever', board_slug='synthetic', fingerprint='0' * 64)
        items = [dict(user=dict(id=1, resume_text='Python'),
                      job=dict(id=number, company_id=1, raw_json='{}'), company_name='Synthetic', fingerprint='0' * 64)
                 for number in (1, 2)]
        client.call.side_effect = [dict(companies=[company]), dict(saved=0),
                                  dict(items=items, next=1), dict(saved=True), dict(saved=True),
                                  dict(items=[], next=None)]
        with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                patch.object(pipeline, 'fetch_jobs_for_company', return_value=[]), \
                patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(runner.career_sources, 'prepare_job', side_effect=[requests.ReadTimeout(), items[1]['job']]), \
                patch.object(pipeline, 'score_job_for_user', return_value={}) as score:
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        score.assert_called_once()
        self.assertEqual(score.call_args.args[1]['id'], 2)

    def test_board_diagnostics_identify_failure_without_private_payload(self):
        client = MagicMock()
        companies = [dict(id=number, name="Synthetic", ats_type="lever", board_slug="synthetic", fingerprint="0" * 64)
                     for number in (1, 2, 3)]
        response = requests.Response()
        response.status_code = 404
        error = requests.HTTPError("private response and credentials", response=response)
        client.call.side_effect = [dict(companies=companies), ValueError("private snapshot"), dict(saved=0), dict(items=[], next=None)]
        with patch.object(pipeline, "GROQ_API_KEY", "synthetic"), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=[error, [], []]), \
                patch.object(runner.time, "monotonic", return_value=0), \
                self.assertLogs(runner.logger, level="INFO") as logs:
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        output = " ".join(logs.output)
        self.assertIn("company_id=1 stage=fetch error=HTTPError http_status=404", output)
        self.assertIn("company_id=2 stage=snapshot error=ValueError", output)
        self.assertIn("boards_succeeded=1 boards_total=3 partial_failure=True", output)
        self.assertIn("eligible_accounts=0 evaluations_attempted=0", output)
        self.assertNotIn("private", output)
        self.assertNotIn("credentials", output)

    def test_evening_fetch_needs_no_groq_and_never_scores_or_emails(self):
        client = MagicMock()
        companies = [dict(id=1, name="Synthetic", ats_type="lever", board_slug="synthetic", fingerprint="0" * 64)]
        client.call.side_effect = [dict(companies=companies), dict(saved=0)]
        with patch.object(pipeline, "GROQ_API_KEY", ""), \
                patch.object(pipeline, "fetch_jobs_for_company", return_value=[]), \
                patch.object(pipeline, "score_job_for_user") as score, \
                patch.object(runner, "send_emails") as emails, \
                patch.object(runner, "HostedClient", return_value=client), \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.main(["fetch"]), 0)
        self.assertEqual([call.args[0] for call in client.call.call_args_list], ["companies", "snapshot"])
        score.assert_not_called()
        emails.assert_not_called()
        client.close.assert_called_once()

    def test_observed_worker_chunks_after_deduplication_and_reports_failed_transfer(self):
        company = dict(id=1, name='Synthetic', ats_type='lever', board_slug='synthetic',
                       career_source='wipro', fingerprint='0' * 64)
        jobs = [dict(external_id=str(number), title='Engineer', raw_json={}) for number in range(3)]
        for fail_last in (False, True):
            client = MagicMock()
            client.call.side_effect = ([dict(companies=[company]), dict(saved=2), requests.Timeout()]
                                       if fail_last else [dict(companies=[company]), dict(saved=2), dict(saved=1)])
            with patch.object(runner.career_sources, 'fetch', return_value=jobs + [jobs[0]]), \
                    patch.object(runner, 'MAX_JOBS', 2), \
                    patch.object(runner.time, 'monotonic', return_value=0):
                if fail_last:
                    with self.assertLogs(runner.logger, level='ERROR'), self.assertRaises(RuntimeError):
                        runner.fetch_and_score(client, 420, fetch_only=True)
                else:
                    self.assertEqual(runner.fetch_and_score(client, 420, fetch_only=True), 0)
            batches = [call.args[1] for call in client.call.call_args_list if call.args[0] == 'snapshot']
            self.assertEqual([len(batch['jobs']) for batch in batches], [2, 1])
            self.assertTrue(all(batch['mode'] == 'observed' for batch in batches))

    def test_evening_partial_failure_reports_failure_without_scoring(self):
        client = MagicMock()
        companies = [dict(id=number, name="Synthetic", ats_type="lever", board_slug="synthetic", fingerprint="0" * 64)
                     for number in (1, 2)]
        client.call.side_effect = [dict(companies=companies), dict(saved=0)]
        def download(company):
            if company['id'] == 1:
                raise requests.Timeout()
            return []
        with patch.object(pipeline, "GROQ_API_KEY", ""), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=download), \
                patch.object(runner.time, 'sleep'), \
                patch.object(pipeline, "score_job_for_user") as score, \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 420, fetch_only=True), 1)
        score.assert_not_called()
        self.assertEqual(client.call.call_args.args[1]["company_id"], 2)

    def test_evening_budget_defers_remaining_boards(self):
        client = MagicMock()
        client.call.return_value = dict(companies=[{}])
        with patch.object(pipeline, "fetch_jobs_for_company") as fetch, \
                patch.object(runner.time, "monotonic", return_value=300):
            self.assertEqual(runner.fetch_and_score(client, 420, fetch_only=True), 1)
        fetch.assert_not_called()

    def test_partial_fetch_failure_and_no_successful_boards(self):
        client = MagicMock()
        companies = [dict(id=number, name="Synthetic", ats_type="lever", board_slug="synthetic", fingerprint="0" * 64)
                     for number in (1, 2)]
        client.call.side_effect = [dict(companies=companies), dict(saved=0), dict(items=[], next=None)]
        def download(company):
            if company['id'] == 1:
                raise requests.Timeout()
            return []
        with patch.object(pipeline, "GROQ_API_KEY", "synthetic"), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=download), \
                patch.object(runner.time, 'sleep'), \
                patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        self.assertEqual(client.call.call_args_list[1].args[1]["company_id"], 2)
        client.call.side_effect = None
        client.call.return_value = dict(companies=companies)
        with patch.object(pipeline, "GROQ_API_KEY", "synthetic"), \
                patch.object(pipeline, "fetch_jobs_for_company", side_effect=requests.Timeout()), \
                patch.object(runner.time, 'sleep'), \
                patch.object(runner.time, "monotonic", return_value=0):
            with self.assertRaises(RuntimeError):
                runner.fetch_and_score(client, 2100)

    def test_matching_time_budget_makes_no_board_calls(self):
        client = MagicMock()
        client.call.return_value = dict(companies=[{}])
        with patch.object(pipeline, "GROQ_API_KEY", "synthetic"), \
                patch.object(pipeline, "fetch_jobs_for_company") as fetch, \
                patch.object(runner.time, "monotonic", return_value=2100):
            self.assertEqual(runner.fetch_and_score(client, 2100), 1)
        fetch.assert_not_called()

    def test_email_pagination_budget_and_failure(self):
        client = MagicMock()
        client.call.side_effect = [dict(next=1, sent=True), dict(next=None, sent=False),
                                   dict(done=True, sent=False)]
        with patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.send_emails(client, 420), 0)
        self.assertEqual([call.args for call in client.call.call_args_list], [
            ("email", {"after": 0}), ("email", {"after": 1}),
            ("email/onboarding-reminder", {})])
        client.reset_mock()
        with patch.object(runner.time, "monotonic", return_value=400):
            self.assertEqual(runner.send_emails(client, 420), 1)
        client.call.assert_not_called()
        client.call.side_effect = requests.Timeout("private")
        with patch.object(runner, "HostedClient", return_value=client), self.assertLogs(runner.logger, level="ERROR") as logs:
            self.assertEqual(runner.main(["email"]), 1)
        client.close.assert_called_once()
        self.assertNotIn("private", " ".join(logs.output))

    def test_onboarding_reminders_continue_until_hosted_queue_is_done(self):
        client = MagicMock()
        client.call.side_effect = [dict(done=False, sent=True), dict(done=True, sent=False)]
        with patch.object(runner.time, "monotonic", return_value=0):
            self.assertEqual(runner.send_onboarding_reminders(client, 420), 0)
        self.assertEqual([call.args for call in client.call.call_args_list], [
            ("email/onboarding-reminder", {}), ("email/onboarding-reminder", {})])

    def test_cursor_and_configuration_validation(self):
        for value in (True, 0, -1, "1"):
            with self.assertRaises(ValueError):
                runner.cursor(value, 0)
        with patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY="", STUDENTCONNECT_BASE_URL=""):
            with self.assertRaises(ValueError):
                runner.HostedClient()

    def test_http_limits_redirects_and_cleanup(self):
        with patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY=KEY,
                        STUDENTCONNECT_BASE_URL="https://example.test"), patch.object(runner.requests, "Session") as session:
            client = runner.HostedClient()
            response = session.return_value.request.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b'{"next":null}']
            self.assertEqual(client.call("email", {"after": 0}), {"next": None})
            session.return_value.cookies.clear.assert_called_once_with()
            self.assertFalse(session.return_value.request.call_args.kwargs["allow_redirects"])
            response.status_code = 302
            with self.assertRaises(runner.HostedOperationError) as error:
                client.call("companies")
            self.assertEqual(error.exception.status, 302)
            response.status_code = 200
            response.iter_content.return_value = [b"x" * (cloud_worker.MAX_BODY_BYTES + 1)]
            with self.assertRaises(ValueError):
                client.call("companies")
            client.close()
            session.return_value.close.assert_called_once()

    def test_feed_upload_timeout_is_bounded_and_does_not_change_other_requests(self):
        with patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY=KEY,
                        STUDENTCONNECT_BASE_URL="https://example.test"), patch.object(runner.requests, "Session") as session:
            response = session.return_value.request.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b'{}']
            client = runner.HostedClient()
            try:
                for route, payload, expected in (("snapshot", {}, (30, 90)),
                                                  ("observations", {}, (30, 90)),
                                                  ("companies", None, (10, 90)),
                                                  ("email", {}, (10, 90)),
                                                  ("groq-status", {}, (10, 20))):
                    with self.subTest(route=route):
                        client.call(route, payload)
                        self.assertEqual(session.return_value.request.call_args.kwargs["timeout"], expected)
            finally:
                client.close()


class LocalHostedWatcherTests(unittest.TestCase):
    def setUp(self):
        telemetry = patch.object(runner, 'report_health')
        telemetry.start()
        self.addCleanup(telemetry.stop)

    def test_preview_makes_no_external_calls(self):
        with patch.object(watcher, 'run_cycle') as cycle, patch.object(runner, 'HostedClient') as client:
            self.assertEqual(watcher.main([]), 0)
        cycle.assert_not_called()
        client.assert_not_called()

    def test_cycle_matches_then_sends_immediately_and_closes(self):
        client = MagicMock()
        with patch.object(runner, 'HostedClient', return_value=client), \
                patch.object(runner, 'fetch_and_score', return_value=0) as matching, \
                patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(runner, 'send_emails', return_value=0) as email:
            self.assertEqual(watcher.run_cycle("groq"), 0)
        matching.assert_called_once_with(client, runner.MATCHING_SECONDS, fetch_only=False, provider="groq")
        email.assert_called_once_with(client, runner.EMAIL_SECONDS, matches_only=True)
        client.close.assert_called_once()

    def test_local_similarity_cycle_sends_similarity_digest_from_hosted_data(self):
        client = MagicMock()
        with patch.object(runner, 'HostedClient', return_value=client), \
                patch.object(runner, 'fetch_and_score', return_value=0) as matching, \
                patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(runner, 'send_emails', return_value=0) as email:
            self.assertEqual(watcher.run_cycle("similarity"), 0)
        matching.assert_called_once_with(client, runner.MATCHING_SECONDS, fetch_only=False, provider="similarity")
        email.assert_called_once_with(client, runner.EMAIL_SECONDS, similarity_only=True)
        client.close.assert_called_once()

    def test_fetch_only_cycle_skips_comparison_and_email(self):
        client = MagicMock()
        with patch.object(runner, 'HostedClient', return_value=client), \
                patch.object(runner, 'fetch_and_score', return_value=0) as matching, \
                patch.object(runner.time, 'monotonic', return_value=0), \
                patch.object(runner, 'send_emails') as email:
            self.assertEqual(watcher.run_cycle(fetch_only=True), 0)
        matching.assert_called_once_with(client, runner.MATCHING_SECONDS, fetch_only=True, provider="deterministic")
        email.assert_not_called()
        client.close.assert_called_once()

    def test_fetch_only_flag_reaches_each_run_cycle(self):
        with patch.object(watcher, 'exclusive_cycle'), \
                patch.object(watcher, 'run_cycle', return_value=0) as cycle:
            self.assertEqual(watcher.main(['--run', '--fetch-only', '--once']), 0)
        cycle.assert_called_once_with("deterministic", fetch_only=True)

    def test_failed_matching_never_sends_and_always_closes(self):
        for failure in (1, requests.Timeout('private')):
            client = MagicMock()
            with patch.object(runner, 'HostedClient', return_value=client), \
                    patch.object(runner, 'fetch_and_score', side_effect=[failure]), \
                    patch.object(runner, 'send_emails') as email:
                if isinstance(failure, Exception):
                    with self.assertRaises(requests.Timeout):
                        watcher.run_cycle()
                else:
                    self.assertEqual(watcher.run_cycle(), 1)
            email.assert_not_called()
            client.close.assert_called_once()

    def test_watch_waits_one_hour_then_stops_on_failure(self):
        with patch.object(watcher, 'exclusive_cycle'), \
                patch.object(watcher, 'run_cycle', side_effect=[0, 1]) as cycle, \
                patch.object(watcher.time, 'sleep') as sleep:
            self.assertEqual(watcher.main(['--run', '--provider', 'similarity']), 1)
        self.assertEqual(cycle.call_count, 2)
        self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 3600)

    def test_once_interrupt_and_uncertain_errors_do_not_retry(self):
        for outcome, expected in ((0, 0), (KeyboardInterrupt(), 130), (requests.Timeout('private'), 1)):
            with patch.object(watcher, 'exclusive_cycle'), \
                    patch.object(watcher, 'run_cycle', side_effect=[outcome]) as cycle, \
                    patch.object(watcher.time, 'sleep') as sleep:
                self.assertEqual(watcher.main(['--run', '--once']), expected)
            cycle.assert_called_once()
            sleep.assert_not_called()

    def test_immediate_pagination_uses_distinct_hosted_route(self):
        client = MagicMock()
        client.call.side_effect = [dict(next=1, sent=True), dict(next=None, sent=False)]
        with patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.send_emails(client, 420, immediate=True), 0)
        self.assertEqual([call.args for call in client.call.call_args_list], [
            ('email/immediate', dict(after=0)), ('email/immediate', dict(after=1))])

    def test_matches_only_email_uses_distinct_hosted_route(self):
        client = MagicMock()
        client.call.side_effect = [dict(next=None, sent=False)]
        with patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.send_emails(client, 420, matches_only=True), 0)
        client.call.assert_called_once_with('email/matches', dict(after=0))

    def test_similarity_email_uses_distinct_hosted_route(self):
        client = MagicMock()
        client.call.side_effect = [dict(next=None, sent=False)]
        with patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.send_emails(client, 420, similarity_only=True), 0)
        client.call.assert_called_once_with('email/similarity', dict(after=0))


if __name__ == "__main__":
    unittest.main()
