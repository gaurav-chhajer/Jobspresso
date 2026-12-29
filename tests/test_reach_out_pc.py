"""Offline round trips between hosted Reach Out and the PC lookup worker."""

from datetime import timedelta
import os
import unittest
from unittest.mock import Mock, patch

import requests

from backend import prospeo_contacts, reach_out_packs
from scripts import run_contact_worker
from tests import test_admin_integration, test_prospeo_contacts, test_web_flows


KEY = 'ab' * 32
NOW = test_admin_integration.NOW
HEADERS = {'Authorization': 'Bearer ' + KEY}
SEARCH = '/jobs/1/reach-out/search'
REVEAL = '/jobs/1/reach-out/reveal/1'
PREFIX = '/internal/worker/'


class ReachOutPCTests(unittest.TestCase):
    post = test_web_flows.WebFlowTests.post
    second_user = test_admin_integration.AdminIntegrationTests.second_user

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'STUDENTCONNECT_WORKER_KEY': KEY, 'PROSPEO_API_KEY': 'fixture'}))
        with patch('backend.hosting.application_settings', return_value=('https://localhost', True, KEY)):
            test_web_flows.WebFlowTests.setUp(self)
        self.assertFalse(self.app.config['REACH_OUT_ENABLED'])
        # Exercise the opt-in worker flow independently of the hosted beta gate.
        self.app.config['REACH_OUT_ENABLED'] = True
        test_web_flows.WebFlowTests.seed_user(self)
        self.enterContext(patch('backend.reach_out_pc.utc_now', return_value=NOW))
        self.worker = self.app.test_client(use_cookies=False)
        self.client_adapter = Mock()
        self.client_adapter.call.side_effect = self.worker_call

    def worker_call(self, path, payload):
        response = self.worker.post(PREFIX + path, json=payload, headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        return response.json

    def run_worker(self, *replies):
        with patch.object(prospeo_contacts, 'request_data', side_effect=replies) as provider:
            self.assertTrue(run_contact_worker.process_one(self.client_adapter, packs_enabled=True))
        return [call.args[0] for call in provider.call_args_list]

    def test_search_then_reveal_use_pc_and_charge_once(self):
        record = test_prospeo_contacts.record()
        with patch.object(prospeo_contacts, 'request_data') as outbound:
            first = self.post(SEARCH, {})
            second = self.post(SEARCH, {})
            outbound.assert_not_called()
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json, second.json)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (5, 1))
        self.assertIsNone(self.worker_call('contacts/claim', {})['task'])
        self.assertEqual(self.run_worker({'response': {'remaining_credits': 80}}, {'results': [record]}),
                         ['account-information', 'search-person'])
        self.assertEqual(self.post(SEARCH, first.json).status_code, 200)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (5, 0))
        self.assertNotIn(b'priya1@alpha.example', self.client.get('/jobs/1/reach-out').data)
        reveal = self.post(REVEAL, {})
        self.assertEqual(reveal.status_code, 202)
        self.assertEqual(self.run_worker(record), ['enrich-person'])
        submitted = self.client_adapter.call.call_args.args[1]
        self.assertTrue(self.worker_call('contacts/pack-result', submitted)['duplicate'])
        self.assertEqual(self.post(REVEAL, reveal.json).status_code, 200)
        self.assertIn(b'priya1@alpha.example', self.client.get('/jobs/1/reach-out').data)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 78)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (4, 0))

    def test_missing_email_preserves_credit_and_can_be_retried_explicitly(self):
        record = test_prospeo_contacts.record()
        self.assertEqual(self.post(SEARCH, {}).status_code, 202)
        self.run_worker({'response': {'remaining_credits': 80}}, {'results': [record]})
        reveal = self.post(REVEAL, {})
        self.run_worker(None)
        self.assertEqual(self.post(REVEAL, reveal.json).status_code, 404)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 79)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (5, 0))
        self.assertEqual(self.post(REVEAL, {}).status_code, 202)

    def test_provider_transport_failure_keeps_reservation_and_preserves_user_credit(self):
        search = self.post(SEARCH, {})
        self.run_worker({'response': {'remaining_credits': 80}}, requests.exceptions.ReadTimeout())
        failed = self.post(SEARCH, search.json)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 79)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (5, 1))
        self.assertIsNone(self.worker_call('contacts/claim', {'packs': True})['task'])

    def test_crashed_worker_claim_is_never_reissued(self):
        search = self.post(SEARCH, {})
        task = self.worker_call('contacts/claim', {'packs': True})['task']
        with patch('backend.reach_out_pc.utc_now', return_value=NOW + timedelta(minutes=4)):
            self.assertIsNone(self.worker_call('contacts/claim', {'packs': True})['task'])
            self.assertEqual(self.post(SEARCH, search.json).status_code, 503)
            late = self.worker.post(PREFIX + 'contacts/pack-result', headers=HEADERS, json={
                'lookup_id': task['lookup_id'], 'claim_token': task['claim_token'], 'available': 90,
                'called': True, 'result': {'results': []}, 'error_code': None,
            })
            self.assertEqual(late.status_code, 409)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 99)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (5, 1))

    def test_worker_authentication_and_busy_user_limit(self):
        search = self.post(SEARCH, {})
        self.assertEqual(search.status_code, 202)
        self.assertEqual(self.post('/jobs/2/reach-out/search', {}).status_code, 409)
        unauthenticated = self.worker.post(PREFIX + 'contacts/claim', json={'packs': True})
        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(self.post(SEARCH, {'lookup_id': 'invalid'}).status_code, 400)

    def test_disabled_account_cannot_start_a_queued_provider_request(self):
        self.assertEqual(self.post(SEARCH, {}).status_code, 202)
        with self.conn:
            self.conn.execute('UPDATE users SET active=0 WHERE id=1')
        self.assertIsNone(self.worker_call('contacts/claim', {'packs': True})['task'])
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 100)

    def test_second_account_reuses_cache_without_unlocking_the_first_accounts_email(self):
        record = test_prospeo_contacts.record()
        first = self.post(SEARCH, {})
        self.second_user()
        with self.conn:
            self.conn.execute('UPDATE accounts SET email_verified=1 WHERE user_id=2')
        other = self.app.test_client()
        with other.session_transaction() as session:
            session['user_id'], session['session_version'] = 2, 0
        self.assertEqual(self.post(SEARCH, {}, other).json, first.json)
        self.run_worker({'response': {'remaining_credits': 80}}, {'results': [record]})
        self.assertEqual(self.post(SEARCH, first.json, other).status_code, 200)
        self.assertEqual(self.post(REVEAL, {}).status_code, 202)
        self.run_worker(record)
        self.assertIn(b'priya1@alpha.example', self.client.get('/jobs/1/reach-out').data)
        self.assertNotIn(b'priya1@alpha.example', other.get('/jobs/1/reach-out').data)
        self.assertEqual(reach_out_packs.balances(self.conn, 2, NOW), (5, 0))
        self.assertEqual(self.post(REVEAL, {}, other).status_code, 200)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 78)
        self.assertEqual(reach_out_packs.balances(self.conn, 2, NOW), (4, 0))
