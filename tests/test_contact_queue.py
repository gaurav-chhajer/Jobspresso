"""Offline checks for company-scoped, authenticated PC contact discovery."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from backend import prospeo_contacts
from scripts import run_contact_worker
from tests import test_contact_discovery


KEY = 'ab' * 32
HEADERS = {'Authorization': 'Bearer ' + KEY}
CONTACT = dict(test_contact_discovery.CONTACT, source_url=prospeo_contacts.SOURCE_URL,
               evidence=prospeo_contacts.EVIDENCE_PREFIX + 'VERIFIED; method: SMTP')


class ContactQueueTests(unittest.TestCase):
    seed_user = test_contact_discovery.AdminContactTests.seed_user
    post = test_contact_discovery.AdminContactTests.post

    def setUp(self):
        test_contact_discovery.AdminContactTests.setUp(self)
        self.environment = patch.dict(os.environ, {'STUDENTCONNECT_WORKER_KEY': KEY})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.worker = self.app.test_client(use_cookies=False)

    def enqueue(self):
        with patch('backend.hosting.application_settings', return_value=('https://example.com', True, KEY)), \
                patch('backend.contact_discovery.discover') as discovery:
            result = self.post('/jobs/1/reach-out/contacts', {'retry': 'yes'})
            self.assertEqual(result.status_code, 302)
            discovery.assert_not_called()

    def claim(self):
        return self.worker.post('/internal/worker/contacts/claim', json={}, headers=HEADERS)

    def save(self, task, contacts=None, error_code=None):
        value = {key: task[key] for key in ('company_id', 'run_id', 'claim_token')}
        value.update(contacts=[CONTACT] if contacts is None else contacts, error_code=error_code)
        return self.worker.post('/internal/worker/contacts/result', json=value, headers=HEADERS)

    def test_click_queues_company_and_worker_saves_contacts_for_other_jobs(self):
        with self.conn:
            self.conn.execute('UPDATE jobs SET company_id=1 WHERE id=2')
        self.enqueue()
        task = self.claim().json['task']
        self.assertEqual(task['company'], 'Alpha')
        self.assertIsNone(self.claim().json['task'])
        self.assertEqual(self.save(task).json, {'saved': True, 'duplicate': False})
        self.assertEqual(self.save(task).json, {'saved': True, 'duplicate': True})
        self.assertIn(b'priya@alpha.example', self.client.get('/admin/jobs/2/contact-preview').data)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT status FROM company_contact_searches').fetchone()[0], 'complete')
        with patch('backend.contact_discovery.discover') as discovery:
            self.post('/jobs/2/reach-out/contacts', {})
            discovery.assert_not_called()
        self.assertIsNone(self.claim().json['task'])

    def test_claim_and_result_require_worker_authentication_and_no_browser_cookies(self):
        self.assertEqual(self.worker.post('/internal/worker/contacts/claim', json={}).status_code, 401)
        self.assertEqual(self.client.post('/internal/worker/contacts/claim', json={}, headers=HEADERS).status_code, 401)
        self.assertEqual(self.worker.post('/internal/worker/contacts/result', json={}).status_code, 401)

    def test_expired_lease_can_be_reclaimed_and_old_worker_cannot_write(self):
        self.enqueue()
        old = self.claim().json['task']
        with self.conn:
            self.conn.execute("UPDATE contact_discovery_tasks SET lease_until='2020-01-01T00:00:00+00:00'")
        self.assertEqual(self.save(old).status_code, 409)
        new = self.claim().json['task']
        self.assertNotEqual(old['claim_token'], new['claim_token'])
        self.assertEqual(self.save(old).status_code, 409)
        self.assertEqual(self.save(new).status_code, 200)

    def test_superseded_run_does_not_accept_old_result(self):
        self.enqueue()
        old = self.claim().json['task']
        with self.conn:
            self.conn.execute("UPDATE company_contact_searches SET started_at='2020-01-01T00:00:00+00:00'")
        self.enqueue()
        self.assertEqual(self.save(old).status_code, 409)

    def test_failed_provider_response_is_visible_and_does_not_save_contacts(self):
        self.enqueue()
        self.assertEqual(self.save(self.claim().json['task'], [], 'prospeo_credits_exhausted').status_code, 200)
        self.assertEqual(self.conn.execute('SELECT status FROM company_contact_searches').fetchone()[0], 'failed')
        self.assertIn(b'insufficient free credits', self.client.get('/admin/jobs/1/contact-preview').data)

    def test_invalid_or_unverified_results_are_rejected_atomically(self):
        self.enqueue()
        task = self.claim().json['task']
        for change in (dict(email='careers@alpha.example'), dict(email='p****@alpha.example'),
                       dict(role='Grievance Officer'), dict(evidence='not verified'),
                       dict(source_url='https://unrelated.example'), dict(name='')):
            with self.subTest(change=change):
                self.assertEqual(self.save(task, [dict(CONTACT, **change)]).status_code, 400)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 0)
        self.assertEqual(self.save(task).status_code, 200)

    def test_empty_queue_and_invalid_claim(self):
        self.assertEqual(self.claim().json, {'task': None})
        self.assertEqual(self.worker.post('/internal/worker/contacts/claim', json={'extra': True}, headers=HEADERS).status_code, 400)


class ContactWorkerTests(unittest.TestCase):
    def test_existing_startup_owns_and_stops_contact_thread(self):
        from scripts import start_hosted_worker, watch_hosted_jobs, worker_services
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'data').mkdir()
            thread = MagicMock()
            thread.is_alive.return_value = False
            with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture'}), \
                    patch.object(start_hosted_worker, 'PROJECT_ROOT', root), \
                    patch.object(start_hosted_worker, 'load_hosted_environment'), \
                    patch.object(worker_services, 'start'), \
                    patch.object(start_hosted_worker.threading, 'Thread', return_value=thread) as constructor, \
                    patch.object(watch_hosted_jobs, 'main', return_value=0):
                self.assertEqual(start_hosted_worker.main(), 0)
            thread.start.assert_called_once()
            thread.join.assert_called_once_with(timeout=240)
            self.assertTrue(constructor.call_args.kwargs['args'][0].is_set())

    def test_worker_reveals_once_and_reports_only_owned_result(self):
        task = dict(company_id=1, company='Alpha', run_id='a' * 32, claim_token='b' * 32)
        client = MagicMock()
        client.call.side_effect = [{'task': task}, {'saved': True}]
        with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture'}), \
                patch.object(prospeo_contacts, 'contacts', return_value=[CONTACT]) as provider:
            self.assertTrue(run_contact_worker.process_one(client))
        provider.assert_called_once()
        result = client.call.call_args.args[1]
        self.assertEqual(result['contacts'], [CONTACT])
        self.assertEqual(result['claim_token'], task['claim_token'])
        self.assertNotIn('company', result)

    def test_worker_records_explicit_provider_failure_without_raw_response(self):
        task = dict(company_id=1, company='Alpha', run_id='a' * 32, claim_token='b' * 32)
        client = MagicMock()
        client.call.side_effect = [{'task': task}, {'saved': True}]
        with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture'}), \
                patch.object(prospeo_contacts, 'contacts', side_effect=prospeo_contacts.ProspeoError('prospeo_rate_limit')):
            self.assertTrue(run_contact_worker.process_one(client))
        self.assertEqual(client.call.call_args.args[1]['error_code'], 'prospeo_rate_limit')

    def test_worker_does_not_call_provider_for_empty_queue_or_invalid_task(self):
        client = MagicMock()
        with patch.object(prospeo_contacts, 'contacts') as provider:
            client.call.return_value = {'task': None}
            self.assertFalse(run_contact_worker.process_one(client))
            client.call.return_value = {'task': {'company_id': True}}
            with self.assertRaises(ValueError):
                run_contact_worker.process_one(client)
            provider.assert_not_called()
