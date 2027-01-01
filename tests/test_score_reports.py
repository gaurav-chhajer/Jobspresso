from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import MagicMock, patch

from backend import hosted_storage, pipeline_skeleton as pipeline, score_reports
from scripts import run_cloud_worker as runner
from tests import test_cloud_worker


class FormatTests(unittest.TestCase):
    def test_round_trip_keeps_every_value_and_old_text_stays_readable(self):
        report = {'score': 70, 'explanation': 'Caf\u00e9 \u2014 \u20b9', 'requirement_evidence': [{'jd': 'Python', 'criteria': []}] * 20}
        stored = score_reports.encode(report)
        self.assertEqual(json.loads(score_reports.decode(stored)), report)
        self.assertLess(len(stored), len(json.dumps(report)) / 3)
        self.assertEqual(score_reports.decode('{"score": 1}'), '{"score": 1}')
        self.assertIsNone(score_reports.decode(None))

    def test_released_dictionary_is_unchanged(self):
        # Changing it makes every stored report unreadable; add a new format byte instead.
        self.assertEqual(hashlib.sha256(score_reports._DICTIONARY).hexdigest(), '625f55e6abb420d68f45662f8f9cd08a23a7c381abd9657fa142b70c79921ff0')

    def test_damaged_or_oversized_reports_are_rejected(self):
        stored = score_reports.encode({'score': 70, 'text': 'x' * 5000})
        for value in (b'', b'\x09abc', stored[:-3], stored[:4] + b'\xff\xff' + stored[6:]):
            with self.subTest(value=value[:4]), self.assertRaises(ValueError):
                score_reports.decode(value)
        with patch.object(score_reports, 'MAX_REPORT_BYTES', 100), self.assertRaises(ValueError):
            score_reports.decode(stored)


class HostedReportTests(unittest.TestCase):
    setUp = test_cloud_worker.CloudEndpointTests.setUp
    call = test_cloud_worker.CloudEndpointTests.call

    def result(self, item):
        scorer = type('Scorer', (), {'conn': self.local})()
        with patch('backend.career_sources.prepare_job', side_effect=lambda value: dict(value)), \
                patch('backend.semantic_similarity.fuzzy_skill_matches', return_value=[]):
            return pipeline.score_job_deterministic(item['user'], item['job'], item['company_name'], scorer, local_only=True)

    def save_all(self):
        self.local = sqlite3.connect(':memory:')
        self.addCleanup(self.local.close)
        items = self.call('work?queue=backlog').json['items']
        batch = [dict(user_id=1, job_id=i['job']['id'], fingerprint=i['fingerprint'], result=self.result(i)) for i in items]
        reply = self.call('score-batch', {'items': batch}).json['results']
        self.assertTrue(all(entry.get('saved') for entry in reply), reply)
        return batch

    def row(self, job_id=1):
        return self.conn.execute('SELECT * FROM scores WHERE job_id=? AND user_id=1', (job_id,)).fetchone()

    def remove_reports(self):
        with patch.object(score_reports, 'LIMIT_BYTES', 0), patch.object(score_reports, 'TRIM_TO_BYTES', 0), self.conn:
            return score_reports.trim(self.conn)

    def browser(self):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['user_id'], session['session_version'] = 1, 0
        return client

    def page(self, job_id=1):
        with closing(self.browser().get(f'/jobs?job={job_id}')) as response:
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)

    def test_saved_report_is_compressed_counted_and_displayed(self):
        batch = self.save_all()
        row = self.row()
        self.assertIsInstance(row['deterministic_json'], bytes)
        self.assertEqual(row['report_bytes'], len(row['deterministic_json']))
        expected = next(entry['result'] for entry in batch if entry['job_id'] == 1)
        self.assertEqual(json.loads(score_reports.decode(row['deterministic_json'])), expected['deterministic_breakdown'])
        page = self.page()
        self.assertIn('Requirement-by-requirement evidence', page)
        self.assertNotIn('Loading the explanation', page)

    def test_allowance_removes_outdated_then_low_scores_and_keeps_every_score(self):
        self.save_all()
        with self.conn:
            self.conn.execute('UPDATE scores SET fit_score=90 WHERE job_id=1')
            self.conn.execute('UPDATE scores SET fit_score=10 WHERE job_id=2')
        size = self.row(1)['report_bytes']
        with patch.object(score_reports, 'LIMIT_BYTES', size), patch.object(score_reports, 'TRIM_TO_BYTES', size), self.conn:
            self.assertEqual(score_reports.trim(self.conn), 1)
            self.assertEqual(score_reports.trim(self.conn), 0)
        self.assertIsNotNone(self.row(1)['deterministic_json'])
        low = self.row(2)
        self.assertEqual((low['deterministic_json'], low['report_bytes'], low['fit_score'], low['is_stale']), (None, 0, 10, 0))
        with self.conn:
            self.conn.execute("UPDATE scores SET deterministic_json=x'0100',report_bytes=2,report_requested_at='2026-12-31' WHERE job_id=2")
            self.conn.execute('UPDATE scores SET is_stale=1 WHERE job_id=1')
        with patch.object(score_reports, 'LIMIT_BYTES', 2), patch.object(score_reports, 'TRIM_TO_BYTES', 2), self.conn:
            score_reports.trim(self.conn)
        self.assertEqual((self.row(1)['report_bytes'], self.row(2)['report_bytes']), (0, 2))

    def test_removed_reports_release_their_space(self):
        self.save_all()
        saved = dict(self.row())
        with self.conn:
            for number in range(10, 510):
                self.conn.execute("""INSERT INTO jobs(id,company_id,external_id,title,url,raw_json,first_seen_at,last_seen_at)
                    VALUES(?,1,?,'T','https://example.test/x','{}','2026-10-01','2026-10-01')""", (number, str(number)))
                copy = dict(saved, id=number, job_id=number, deterministic_json=b'x' * 1200, report_bytes=1200)
                self.conn.execute(f"INSERT INTO scores({','.join(copy)}) VALUES({','.join('?' for _ in copy)})",
                                  tuple(copy.values()))
        before = hosted_storage.used_bytes(self.conn)
        self.assertEqual(self.remove_reports(), 502)
        # Plain updates would leave this space stranded in half-empty pages.
        self.assertGreater(before - hosted_storage.used_bytes(self.conn), 500 * 1200 * 0.8)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scores').fetchone()[0], 502)

    def test_saving_scores_enforces_the_allowance(self):
        with patch.object(score_reports, 'LIMIT_BYTES', 0), patch.object(score_reports, 'TRIM_TO_BYTES', 0):
            self.save_all()
        self.assertEqual(self.conn.execute('SELECT SUM(report_bytes),COUNT(*) FROM scores').fetchone()[:], (0, 2))

    def test_opening_a_removed_report_rebuilds_it_through_the_existing_worker_queue(self):
        self.save_all()
        with self.conn:
            self.conn.execute("UPDATE scores SET scored_at='2026-12-01T00:00:00+00:00'")
            self.conn.execute("UPDATE matching_tasks SET status='complete'")
        before = self.row()
        self.assertEqual(self.remove_reports(), 2)
        self.conn.commit()
        self.assertEqual(self.call('work?queue=first').json['items'], [])
        page = self.page()
        self.assertIn('Loading the explanation', page)
        self.assertNotIn('No named skill gaps recorded', page)
        # The unchanged PC worker serves the request.
        client = MagicMock()
        def hosted(path, data=None):
            response = self.call(path, data)
            self.assertEqual(response.status_code, 200, (path, response.json))
            return response.json
        client.call.side_effect = hosted
        scorer = type('Scorer', (), {'conn': self.local, 'close': lambda self: None})()
        with patch('backend.career_sources.prepare_job', side_effect=lambda value, *args: dict(value)), \
                patch('backend.semantic_similarity.fuzzy_skill_matches', return_value=[]), \
                patch.object(runner.time, 'monotonic', return_value=0):
            self.assertEqual(runner.score_pending_deterministic(client, 2100, scorer), 0)
        after = self.row()
        for name in ('id', 'fit_score', 'reasoning', 'missing_requirements', 'matched_skills', 'scored_at', 'deterministic_json'):
            self.assertEqual(after[name], before[name], name)
        self.assertEqual(self.row(2)['report_bytes'], 0)
        self.assertIn('Requirement-by-requirement evidence', self.page())
        self.assertEqual(self.call('work?queue=first').json['items'], [])

    def test_changed_rebuilt_score_replaces_the_saved_score(self):
        self.save_all()
        with self.conn:
            self.conn.execute("UPDATE scores SET fit_score=1,scored_at='2026-12-01T00:00:00+00:00'")
        self.remove_reports()
        self.page()
        item = self.call('work?queue=first').json['items'][0]
        reply = self.call('score', dict(user_id=1, job_id=1, fingerprint=item['fingerprint'], result=self.result(item)))
        self.assertEqual(reply.json, {'saved': True})
        row = self.row()
        self.assertEqual(json.loads(score_reports.decode(row['deterministic_json']))['score'], row['fit_score'])
        self.assertNotEqual(row['scored_at'], '2026-12-01T00:00:00+00:00')

    def test_saved_score_cannot_be_replaced_without_a_request(self):
        batch = self.save_all()
        self.remove_reports()
        self.assertEqual(self.call('score', batch[0]).json, {'saved': False, 'already_scored': True})

    def test_requests_expire_are_bounded_and_explain_missing_job_text(self):
        self.save_all()
        self.remove_reports()
        now = datetime.now(timezone.utc)
        with patch.object(score_reports, 'MAX_REQUESTS', 1):
            self.assertTrue(score_reports.request(self.conn, 1, 1, now - timedelta(minutes=5)))
            self.assertTrue(score_reports.request(self.conn, 1, 2, now))
        self.assertIsNone(self.row(1)['report_requested_at'])
        self.assertTrue(score_reports.is_pending(self.conn, 1, 2))
        self.assertFalse(score_reports.is_pending(self.conn, 2, 2))
        with self.conn:
            self.conn.execute('UPDATE scores SET report_requested_at=? WHERE job_id=2', ((now - timedelta(hours=2)).isoformat(),))
        self.assertFalse(score_reports.is_pending(self.conn, 1, 2))
        with self.conn:
            self.conn.execute("INSERT INTO job_description_cooldowns(job_id,retry_at,reason) VALUES(1,?,'incomplete')",
                              ((now + timedelta(hours=1)).isoformat(),))
        self.assertIn('Explanation unavailable', self.page())
        self.assertEqual(self.call('work?queue=first').json['items'], [])

    def test_busy_database_does_not_break_the_page(self):
        self.save_all()
        self.remove_reports()
        with patch.object(score_reports, 'request', side_effect=sqlite3.OperationalError('database is locked')), \
                self.assertLogs(self.app.logger, level='WARNING'):
            self.assertIn('Loading the explanation', self.page())

    def test_cleanup_compresses_reports_saved_by_an_earlier_release(self):
        self.save_all()
        text = score_reports.decode(self.row()['deterministic_json'])
        with self.conn:
            self.conn.execute('UPDATE scores SET deterministic_json=?,report_bytes=0 WHERE job_id=1', (text,))
            self.conn.execute("UPDATE scores SET deterministic_json='not json',report_bytes=0 WHERE job_id=2")
        with patch.object(score_reports, 'COMPRESS_BATCH', 1):
            self.assertTrue(self.call('maintenance', {}).json['more'])
            self.assertTrue(self.call('maintenance', {}).json['more'])
            self.assertFalse(self.call('maintenance', {}).json['more'])
        self.assertEqual(json.loads(score_reports.decode(self.row()['deterministic_json'])), json.loads(text))
        self.assertEqual(score_reports.decode(self.row(2)['deterministic_json']), 'not json')

    def test_email_and_rating_survive_a_removed_report(self):
        self.save_all()
        with self.conn:
            self.conn.execute('UPDATE scores SET fit_score=85')
        from backend.scoring_feedback import score_signature
        before = score_signature(self.row())
        self.remove_reports()
        self.assertEqual(score_signature(self.row()), before)
        matches = pipeline.get_unsent_top_matches(self.conn, 1)
        self.assertEqual(len(matches), 2)
        user = dict(id=1, name='Owner', email='owner@example.test')
        with patch.object(pipeline, 'unsubscribe_url', return_value='https://example.test/stop'), \
                patch.object(pipeline, 'site_origin', return_value='https://example.test'):
            for body in (pipeline._render_email_html(user, matches), pipeline._render_email_text(user, matches)):
                self.assertIn(pipeline.REPORT_REMOVED_NOTE, body)
                self.assertNotIn('Gaps', body)


if __name__ == '__main__':
    unittest.main()
