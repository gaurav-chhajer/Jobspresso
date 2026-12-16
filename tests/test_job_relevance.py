"""Isolated migrations, private views, leases, stale fences and worker boundaries."""

import json
import os
import unittest
from unittest.mock import Mock, patch

from backend import cloud_worker, job_relevance as relevance, pipeline_skeleton as pipeline, similarity
from backend.qwen_relevance import encode
from scripts.run_relevance_worker import rerank_pending
from tests import test_web_flows

KEY = 'ef' * 32
HEADERS = {'Authorization': 'Bearer ' + KEY}


class RelevanceTests(unittest.TestCase):
    def setUp(self):
        test_web_flows.WebFlowTests.setUp(self)
        test_web_flows.WebFlowTests.seed_user(self)
        environment = patch.dict(os.environ, STUDENTCONNECT_WORKER_KEY=KEY)
        environment.start()
        self.addCleanup(environment.stop)
        self.worker = self.app.test_client()

    def call(self, path, data):
        response = self.worker.post('/internal/worker/relevance/' + path, json=data, headers=HEADERS)
        self.addCleanup(response.close)
        self.addCleanup(response.request.input_stream.close)
        return response

    def user(self):
        return self.conn.execute('SELECT * FROM users WHERE id=1').fetchone()

    def index(self):
        user = {key: self.user()[key] for key in ('id', 'resume_text', 'preferences_json')}
        jobs = self.conn.execute('SELECT * FROM jobs WHERE is_active=1').fetchall()
        for job in jobs:
            response = self.worker.post('/internal/worker/similarity', headers=HEADERS, json=dict(
                user_id=1, job_id=job['id'], fingerprint=cloud_worker.fingerprint(cloud_worker.work_identity(user, job)),
                result=similarity.result(.7, user['resume_text'], pipeline.extract_job_description(job))))
            self.assertEqual(response.status_code, 200, response.json)
            response.close()
            response.request.input_stream.close()
        relevance.publish_snapshot(self.conn, user)

    def claim(self):
        return self.call('claim', dict(after=0, model_version=relevance.MODEL_VERSION))

    def result(self, work, results=None, failed=False):
        return dict(user_id=work['user_id'], token=work['token'], fingerprint=work['fingerprint'],
                    model_version=work['model_version'], results=results if results is not None else
                    [dict(job_id=item['job_id'], score=item['job_id'] / 100) for item in work['items']], failed=failed)

    def test_cold_view_is_nonblocking_private_and_then_uses_cache(self):
        with patch.object(relevance, 'snapshot', side_effect=AssertionError('Web request scanned the catalog')):
            with self.client.get('/jobs/relevance/status') as response:
                self.assertEqual(response.json['status'], 'refreshing')
        state = relevance.snapshot(self.conn, self.user())
        self.assertEqual((state['status'], state['indexed'], state['eligible']), ('indexing', 0, 2))
        self.assertTrue(relevance.publish_snapshot(self.conn, self.user()))
        with patch.object(relevance, 'snapshot', side_effect=AssertionError('Repeated unchanged scan')):
            self.assertFalse(relevance.publish_snapshot(self.conn, self.user()))
        self.assertIsNone(self.claim().json['work'])
        with patch('backend.qwen_relevance.Reranker', side_effect=AssertionError('Request loaded model')):
            page = self.client.get('/jobs/relevance')
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'0 of 2 eligible roles indexed', page.data)
            page.close()
        outsider = self.app.test_client().get('/jobs/relevance/status')
        self.assertEqual(outsider.status_code, 302)
        outsider.close()
        self.index()
        self.assertEqual(relevance.snapshot(self.conn, self.user())['status'], 'waiting')
        work = self.claim().json['work']
        self.assertIsNone(self.claim().json['work'])
        first = self.result(work, [dict(job_id=1, score=.1)])
        self.assertEqual(self.call('result', first).status_code, 200)
        self.assertEqual(relevance.snapshot(self.conn, self.user())['completed'], 1)
        self.assertEqual(self.call('result', self.result(work)).status_code, 200)
        state = relevance.snapshot(self.conn, self.user())
        self.assertEqual(state['status'], 'complete')
        self.assertEqual([item['job_id'] for item in state['items']], [2, 1])
        self.assertIsNone(self.claim().json['work'])
        response = self.client.get('/jobs/relevance/status')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertNotIn('resume_text', response.get_data(as_text=True))
        response.close()

    def test_catalogue_change_discards_snapshot_without_scanning_on_read(self):
        self.index()
        self.conn.execute("UPDATE jobs SET title='New role' WHERE id=1")
        self.conn.commit()
        with patch.object(relevance, 'snapshot', side_effect=AssertionError('Web request scanned the catalog')):
            with self.client.get('/jobs/relevance/status') as response:
                self.assertEqual(response.json['status'], 'refreshing')
                self.assertNotIn('Software Engineer 1', response.json['html'])
        self.assertTrue(relevance.publish_snapshot(self.conn, self.user()))

    def test_missing_snapshot_shows_only_saved_matching_index_rows(self):
        self.index()
        self.conn.execute('DELETE FROM relevance_snapshots WHERE user_id=1')
        self.conn.execute("UPDATE jobs SET title='New role' WHERE id=1")
        self.conn.commit()
        with patch.object(relevance, 'snapshot', side_effect=AssertionError('Web request scanned the catalog')):
            with self.client.get('/jobs/relevance/status') as response:
                self.assertEqual(response.json['status'], 'refreshing')
                self.assertIn('Software Engineer 2', response.json['html'])
                self.assertNotIn('Software Engineer 1', response.json['html'])
                self.assertNotIn('New role', response.json['html'])

    def test_stale_resume_preferences_job_and_subscription_results_are_rejected(self):
        for sql in ("UPDATE users SET resume_text='SQL experience' WHERE id=1",
                    "UPDATE users SET preferences_json='{\"locations\":[\"London\"]}' WHERE id=1",
                    "UPDATE jobs SET title='Changed job title' WHERE id=1",
                    "UPDATE jobs SET is_active=0 WHERE id=1",
                    "UPDATE accounts SET email_verified=0 WHERE user_id=1",
                    "UPDATE companies SET active=0 WHERE id=1"):
            with self.subTest(sql=sql):
                self.index()
                work = self.claim().json['work']
                self.assertIsNotNone(work)
                self.conn.execute('SAVEPOINT changed')
                self.conn.execute(sql)
                # Other request connection must see the committed change.
                self.conn.execute('RELEASE changed')
                self.conn.commit()
                response = self.call('result', self.result(work))
                self.assertEqual(response.status_code, 409)
                # Restore this synthetic fixture, never user data.
                self.conn.execute("UPDATE users SET resume_text='Python resume',preferences_json='{}' WHERE id=1")
                self.conn.execute("UPDATE jobs SET title='Software Engineer 1',is_active=1 WHERE id=1")
                self.conn.execute('UPDATE accounts SET email_verified=1 WHERE user_id=1')
                self.conn.execute('UPDATE companies SET active=1 WHERE id=1')
                self.conn.execute("UPDATE relevance_tasks SET lease_until='2000-01-01T00:00:00+00:00'")
                self.conn.commit()

    def test_auth_contract_invalid_scores_and_lease_recovery(self):
        denied = self.worker.post('/internal/worker/relevance/claim', json={})
        self.assertEqual(denied.status_code, 401)
        denied.close()
        self.index()
        work = self.claim().json['work']
        for score in (True, None, -1, 1.01, '0.8'):
            self.assertEqual(self.call('result', self.result(work, [dict(job_id=1, score=score)])).status_code, 400)
        self.assertEqual(self.call('result', self.result(work, [dict(job_id=999, score=.1)])).status_code, 400)
        self.assertEqual(self.call('result', dict(self.result(work), model_version='other')).status_code, 409)
        self.conn.execute("UPDATE relevance_tasks SET lease_until='2000-01-01T00:00:00+00:00'")
        self.conn.commit()
        replacement = self.claim().json['work']
        self.assertNotEqual(work['token'], replacement['token'])
        self.assertEqual(self.call('result', self.result(work)).status_code, 409)
        self.assertEqual(self.call('result', self.result(replacement, [], failed=True)).status_code, 200)
        self.assertEqual(relevance.snapshot(self.conn, self.user())['status'], 'failed')
        self.assertIsNone(self.claim().json['work'])

    def test_ten_pair_limit_and_only_shortlist_reranked(self):
        for number in range(3, 24):
            self.conn.execute('''INSERT INTO jobs(company_id,external_id,title,url,location,raw_json,
                first_seen_at,last_seen_at) SELECT company_id,?,title,url,location,raw_json,
                first_seen_at,last_seen_at FROM jobs WHERE id=1''', (str(number),))
        self.conn.commit()
        self.index()
        work = self.claim().json['work']
        self.assertEqual(len(work['items']), 10)
        self.assertEqual(len(relevance.snapshot(self.conn, self.user())['items']), 20)
        self.assertEqual(self.call('result', self.result(work)).status_code, 200)
        self.assertEqual(relevance.snapshot(self.conn, self.user())['completed'], 10)

    def test_worker_runs_isolated_end_to_end_and_cache_avoids_model_calls(self):
        self.index()
        fake = Mock()
        fake.score.return_value = .8

        def call(path, data):
            response = self.call(path.removeprefix('relevance/'), data)
            self.assertEqual(response.status_code, 200, response.json)
            return response.json

        client = Mock(call=call)
        with patch('scripts.run_relevance_worker.time.monotonic', return_value=0):
            self.assertEqual(rerank_pending(client, fake, 10000), 0)
            self.assertEqual(fake.score.call_count, 2)
            self.assertEqual(rerank_pending(client, fake, 10000), 0)
            self.assertEqual(fake.score.call_count, 2)

    def test_job_and_template_text_is_escaped_and_model_inputs_are_bounded(self):
        self.conn.execute("UPDATE jobs SET title='<script>alert(1)</script>' WHERE id=1")
        self.conn.commit()
        self.index()
        response = self.client.get('/jobs/relevance')
        self.assertNotIn(b'<script>alert(1)</script>', response.data)
        response.close()
        for value in ('', None, 'x' * 251001):
            with self.assertRaises(ValueError):
                encode(Mock(), value, 'Engineer', 'Python')

    def test_user_isolation_preferences_model_and_job_cache_invalidation(self):
        self.index()
        work = self.claim().json['work']
        self.assertEqual(self.call('result', self.result(work)).status_code, 200)
        self.conn.execute("UPDATE relevance_results SET model_version='old-model'")
        self.conn.commit()
        self.assertEqual(relevance.snapshot(self.conn, self.user())['completed'], 0)
        self.conn.execute('UPDATE relevance_results SET model_version=?', (relevance.MODEL_VERSION,))
        self.conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(2,'Second owner','other@example.test','Python resume')")
        self.conn.execute("INSERT INTO accounts(user_id,password_hash,created_at,email_verified) VALUES(2,'synthetic','2026-01-01T00:00:00+00:00',1)")
        self.conn.commit()
        other = self.conn.execute('SELECT * FROM users WHERE id=2').fetchone()
        self.assertEqual(relevance.snapshot(self.conn, other)['indexed'], 0)
        self.assertEqual(relevance.snapshot(self.conn, other)['completed'], 0)
        with self.client.session_transaction() as session:
            session['user_id'] = 2
        response = self.client.get('/jobs/relevance/status?user_id=1')
        self.assertNotIn('Deeper review complete', response.json['html'])
        response.close()
        self.conn.execute("UPDATE users SET resume_text='SQL project' WHERE id=1")
        self.conn.commit()
        self.assertEqual(relevance.snapshot(self.conn, self.user())['indexed'], 0)

    def test_worker_failure_is_recorded_and_bad_pages_do_not_loop(self):
        self.index()
        fake = Mock()
        fake.score.side_effect = RuntimeError('synthetic inference failure')

        def call(path, data):
            response = self.call(path.removeprefix('relevance/'), data)
            self.assertEqual(response.status_code, 200)
            return response.json

        with patch('scripts.run_relevance_worker.time.monotonic', return_value=0):
            self.assertEqual(rerank_pending(Mock(call=call), fake, 10000), 1)
            self.assertEqual(relevance.snapshot(self.conn, self.user())['status'], 'failed')
            for page in ({'next': 0, 'work': None}, {'next': 1, 'work': {}},
                         {'next': None, 'work': {}}):
                with self.subTest(page=page), self.assertRaises(ValueError):
                    rerank_pending(Mock(call=Mock(return_value=page)), fake, 10000)
            self.assertEqual(rerank_pending(Mock(), fake, 0), 1)


if __name__ == '__main__':
    unittest.main()
