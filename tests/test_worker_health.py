import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.worker_health import save, observations


class WorkerHealthTests(unittest.TestCase):
    def test_incomplete_coverage_is_visible_without_claiming_success(self):
        value = dict(worker='fetch', company_id=1, state='failed', job_count=5, error_code='coverage_incomplete')
        save(self.conn, value)
        current = observations(self.conn, datetime.now(timezone.utc))[('fetch', 1)]
        self.assertEqual(current['display_state'], 'Coverage incomplete')
        self.assertIsNone(current['last_success_at'])
        self.assertEqual(current['job_count'], 5)
        for change in (dict(worker='score'), dict(company_id=0), dict(state='success')):
            with self.assertRaises(ValueError):
                save(self.conn, dict(value, **change))

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(Path('backend/migrations/059_worker_health.sql').read_text())

    def test_failure_preserves_last_success_and_stale_is_visible(self):
        value = dict(worker='fetch', company_id=1, state='success', job_count=4, error_code='')
        save(self.conn, value)
        original = observations(self.conn, datetime.now(timezone.utc))[('fetch', 1)]
        save(self.conn, dict(value, state='failed', error_code='transfer_error'))
        current = observations(self.conn, datetime.now(timezone.utc) + timedelta(minutes=16))[('fetch', 1)]
        self.assertEqual(current['last_success_at'], original['last_success_at'])
        self.assertEqual(current['display_state'], 'Failed')
        self.assertEqual(original['display_state'], 'Success')

    def test_private_error_text_and_invalid_counts_rejected(self):
        value = dict(worker='score', company_id=0, state='idle', job_count=0, error_code='')
        for invalid in (dict(value, error_code='private response'), dict(value, job_count=-1), dict(value, worker='unknown')):
            with self.assertRaises(ValueError):
                save(self.conn, invalid)

    def test_old_success_is_stale_without_erasing_last_success(self):
        save(self.conn, dict(worker='fetch', company_id=1, state='success', job_count=4, error_code=''))
        original = observations(self.conn, datetime.now(timezone.utc))[('fetch', 1)]
        stamp = datetime.fromisoformat(original['updated_at'])
        self.assertEqual(observations(self.conn, stamp + timedelta(hours=1))[('fetch', 1)]['display_state'], 'Success')
        stale = observations(self.conn, stamp + timedelta(hours=1, seconds=1))[('fetch', 1)]
        self.assertEqual(stale['display_state'], 'Stale')
        self.assertEqual(stale['last_success_at'], original['last_success_at'])
        self.assertEqual(stale['job_count'], 4)

    def test_active_company_reports_keep_running_fetch_fresh(self):
        value = dict(worker='fetch', company_id=0, state='running', job_count=0, error_code='')
        save(self.conn, value)
        old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()
        self.conn.execute('UPDATE worker_health SET updated_at=?', (old,))
        save(self.conn, dict(value, company_id=1, state='success', job_count=3))
        current = observations(self.conn, datetime.now(timezone.utc))[('fetch', 0)]
        self.assertEqual(current['display_state'], 'Running')
        self.assertGreater(current['updated_at'], old)
