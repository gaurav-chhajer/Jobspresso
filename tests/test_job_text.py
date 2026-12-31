"""Posting text stays off the hosted database but remains available for scoring."""

import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend import hosted_storage, job_text, pipeline_skeleton as pipeline
from scripts import job_text_cache, shrink_job_text, worker_services
from tests import test_cloud_worker

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


class SlimTests(unittest.TestCase):
    def test_filters_give_the_same_answer_with_and_without_text(self):
        cases = [
            ('Remote', 'Open to candidates based in India. Stipend ₹15,000 per month'),
            ('Remote', 'You must be authorized to work in the United States.'),
            ('Pune, India', 'Python role, INR 5000'), (None, 'Anything'), ('London', 'Rs role')]
        for key in ('content', 'descriptionPlain', 'descriptionHtml', 'description'):
            for location, text in cases:
                with self.subTest(key=key, location=location, text=text):
                    raw = {key: text, 'employmentType': 'Internship'}
                    full = dict(location=location, raw_json=json.dumps(raw))
                    slim = dict(location=location, raw_json=json.dumps(job_text.slim_raw(raw, location)))
                    self.assertNotIn(text[:12], slim['raw_json'])
                    self.assertEqual(pipeline._admin_india_job_eligible(full), pipeline._admin_india_job_eligible(slim))
                    for minimum in (0, 4000, 10000, 20000):
                        self.assertEqual(pipeline._meets_min_stipend(full, minimum),
                                         pipeline._meets_min_stipend(slim, minimum))

    def test_repeating_is_stable_and_listing_without_text_gets_no_digest(self):
        raw = {'content': 'Python', 'metadata': [1], 'departments': ['x' * 3000]}
        once = job_text.slim_raw(raw, 'Remote')
        self.assertEqual(job_text.slim_raw(once, 'Remote'), once)
        self.assertEqual(once['metadata'], [1])
        self.assertNotIn('departments', once)
        self.assertEqual(job_text.slim_raw({'career_source': 'hotstar', 'content': ' '}, None), {'career_source': 'hotstar'})

    def test_changed_text_changes_digest(self):
        self.assertNotEqual(job_text.slim_raw({'content': 'a'}, None), job_text.slim_raw({'content': 'b'}, None))

    def test_forged_summary_is_rejected(self):
        for value in ({'text_digest': 'x'}, {'text_digest': 'a' * 64, 'text_india': 1, 'text_stipend': None},
                      {'text_digest': 'a' * 64, 'text_india': True, 'text_stipend': -1}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                job_text.slim_raw(value, None)


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(job_text_cache.configure, None)
        self.folder = Path(folder.name)
        job_text_cache.configure(self.folder)

    def test_round_trip_and_missing_entry(self):
        job = dict(location='Remote', raw_json={'content': 'Python ✓'})
        slim, = job_text_cache.store_and_slim([job])
        row = dict(slim, raw_json=json.dumps(slim['raw_json']))
        self.assertEqual(json.loads(job_text_cache.hydrate(row)['raw_json'])['content'], 'Python ✓')
        self.assertIsNone(job_text_cache.get('0' * 64))
        missing = dict(raw_json=json.dumps(dict(slim['raw_json'], text_digest='0' * 64)))
        self.assertIs(job_text_cache.hydrate(missing), missing)
        with self.assertRaises(ValueError):
            job_text_cache.require_text(missing)

    def test_limit_discards_least_recently_used_text(self):
        values = [{'content': str(n) * 50} for n in range(4)]
        for position, value in enumerate(values):
            with patch.object(job_text_cache.time, 'time', return_value=position):
                job_text_cache.put([value])
        with closing(sqlite3.connect(self.folder / job_text_cache.FILENAME)) as conn:
            total = conn.execute('SELECT sum(bytes) FROM texts').fetchone()[0]
        with patch.multiple(job_text_cache, MAX_BYTES=total, TRIM_TO_BYTES=total // 2):
            job_text_cache.put([{'content': 'newest'}])
        self.assertIsNone(job_text_cache.get(job_text.digest(values[0])))
        self.assertIsNotNone(job_text_cache.get(job_text.digest({'content': 'newest'})))

    def test_unusable_cache_defers_posting_instead_of_crashing(self):
        (self.folder / job_text_cache.FILENAME).write_bytes(b'not a database' * 100)
        with self.assertRaises(job_text_cache.JobTextCacheError):
            job_text_cache.put([{'content': 'x'}])

    def test_disabled_cache_leaves_jobs_unchanged(self):
        job_text_cache.configure(None)
        jobs = [dict(location=None, raw_json={'content': 'x'})]
        self.assertIs(job_text_cache.store_and_slim(jobs), jobs)


class HostedTests(unittest.TestCase):
    setUp = test_cloud_worker.CloudEndpointTests.setUp
    call = test_cloud_worker.CloudEndpointTests.call

    def snapshot(self, text='Private posting body', **extra):
        company = self.call('companies').json['companies'][0]
        return self.call('snapshot', dict(company_id=company['id'], fingerprint=company['fingerprint'], jobs=[dict(
            external_id='new', title='Software Engineer', location='Remote', url='https://example.test/new',
            raw_json=dict(content=text, **extra))]))

    def job(self):
        return self.conn.execute("SELECT * FROM jobs WHERE external_id='new'").fetchone()

    def test_uploaded_text_is_never_stored(self):
        self.assertEqual(self.snapshot().json, {'saved': 1})
        for table, in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            for row in self.conn.execute(f'SELECT * FROM "{table}"'):
                self.assertNotIn('Private posting body', repr(tuple(row)))
        self.assertEqual(len(json.loads(self.job()['raw_json'])['text_digest']), 64)

    def test_same_text_keeps_score_current_and_changed_text_marks_it_stale(self):
        self.snapshot()
        self.conn.execute("""INSERT INTO scores(job_id,user_id,fit_score,reasoning,scored_at,is_stale)
            VALUES(?,1,50,'x',?,0)""", (self.job()['id'], NOW.isoformat()))
        self.conn.commit()
        def stale():
            return self.conn.execute('SELECT is_stale FROM scores WHERE job_id=?', (self.job()['id'],)).fetchone()[0]
        self.snapshot()
        self.assertEqual(stale(), 0)
        self.snapshot('Different body')
        self.assertEqual(stale(), 1)

    def test_full_storage_refuses_jobs_but_keeps_existing_data_and_reports(self):
        with patch.object(hosted_storage, 'used_bytes', return_value=hosted_storage.JOB_LIMIT_BYTES):
            with self.assertLogs(self.app.logger, level='ERROR'):
                self.assertEqual(self.snapshot().status_code, 507)
            status = self.call('status').json
        self.assertIsNone(self.job())
        self.assertEqual(status['storage']['percent'], 100)
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.client.get('/internal/worker/status').status_code, 401)

    def test_page_request_is_answered_by_pc_and_expires(self):
        self.snapshot()
        job = dict(self.job())
        with self.assertRaisesRegex(job_text.JobTextUnavailable, 'about a minute'):
            job_text.for_action(self.conn, job)
        worker_services.deliver_text(MagicMock(call=lambda path, data=None: self.call(path, data).json))
        self.conn.rollback()
        # The cache is empty for this text, so the failure is explained instead of repeated.
        with self.assertRaisesRegex(job_text.JobTextUnavailable, 'could not be retrieved'):
            job_text.for_action(self.conn, job)
        self.conn.execute('DELETE FROM job_text_requests')
        self.conn.commit()
        job_text_cache.put([{'content': 'Private posting body'}])
        with self.assertRaises(job_text.JobTextUnavailable):
            job_text.for_action(self.conn, job)
        worker_services.deliver_text(MagicMock(call=lambda path, data=None: self.call(path, data).json))
        described = job_text.for_action(self.conn, job)
        self.assertEqual(pipeline.extract_job_description(described), 'Private posting body')
        self.assertNotIn('Private', self.job()['raw_json'])
        self.conn.execute('UPDATE job_text_requests SET requested_at=?', ((NOW - timedelta(days=900)).isoformat(),))
        self.conn.commit()
        with self.assertRaises(job_text.JobTextUnavailable):
            job_text.for_action(self.conn, job)
        self.assertIsNone(self.conn.execute('SELECT text_json FROM job_text_requests').fetchone()[0])

    def test_invalid_text_delivery_is_rejected(self):
        for value in ({'job_id': 1}, {'job_id': 1, 'parts': {'other': 'x'}}, {'job_id': 1, 'parts': {'content': ' '}}):
            self.assertEqual(self.call('job-text', value).status_code, 400)

    def test_cleanup_removes_only_old_closed_unreferenced_jobs(self):
        self.snapshot()
        old = (NOW - timedelta(days=90)).isoformat()
        def add(name, active=0, seen=old, closed=0):
            return self.conn.execute("""INSERT INTO jobs(company_id,external_id,title,url,raw_json,first_seen_at,
                last_seen_at,is_active,admin_closed) VALUES(1,?,'T',?,'{}',?,?,?,?)""",
                (name, 'https://example.test/' + name, old, seen, active, closed)).lastrowid
        gone = add('gone')
        kept = [add('open', active=1), add('recent', seen=NOW.isoformat()), add('admin', closed=1), add('scored')]
        self.conn.execute("INSERT INTO scores(job_id,user_id,fit_score,reasoning,scored_at) VALUES(?,1,50,'x',?)",
                          (kept[-1], old))
        self.conn.commit()
        self.assertGreaterEqual(hosted_storage.purge_closed(self.conn, NOW), 1)
        ids = {row[0] for row in self.conn.execute('SELECT id FROM jobs')}
        self.assertNotIn(gone, ids)
        self.assertTrue(set(kept) <= ids)
        self.assertIsNone(self.conn.execute('PRAGMA foreign_key_check').fetchone())
        self.assertEqual(self.call('maintenance', {}).json['more'], False)

    def test_shrink_tool_keeps_everything_except_text(self):
        self.conn.execute("UPDATE jobs SET raw_json=? WHERE id=1", (json.dumps({'content': 'Old stored text ' * 50}),))
        self.conn.commit()
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source.db', Path(folder) / 'target.db'
            with closing(sqlite3.connect(source)) as copy:
                self.conn.backup(copy)
            before = source.read_bytes()
            self.assertGreaterEqual(shrink_job_text.shrink(source, target)['jobs_changed'], 1)
            self.assertEqual(source.read_bytes(), before)
            with closing(sqlite3.connect(target)) as copy:
                self.assertNotIn('Old stored', copy.execute('SELECT raw_json FROM jobs WHERE id=1').fetchone()[0])
                query = 'SELECT job_id,user_id,fit_score,is_stale FROM scores ORDER BY id'
                self.assertEqual(copy.execute(query).fetchall(), [tuple(r) for r in self.conn.execute(query)])
                triggers = "SELECT count(*) FROM sqlite_master WHERE type='trigger'"
                self.assertEqual(copy.execute(triggers).fetchone()[0], self.conn.execute(triggers).fetchone()[0])
            with self.assertRaises(ValueError):
                shrink_job_text.shrink(source, target)
