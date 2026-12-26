"""Offline purchase grants, search, reveal, and provider-budget coverage."""

import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from backend import prospeo_contacts, reach_out_packs
from tests import test_admin_integration, test_prospeo_contacts


class ReachOutPackTests(unittest.TestCase):
    seed_user = test_admin_integration.AdminIntegrationTests.seed_user
    second_user = test_admin_integration.AdminIntegrationTests.second_user
    post = test_admin_integration.AdminIntegrationTests.post

    def setUp(self):
        test_admin_integration.AdminIntegrationTests.setUp(self)
        self.enterContext(patch.dict(os.environ, {'PROSPEO_API_KEY': 'test-key'}))
        self.now = test_admin_integration.NOW

    def search(self):
        return self.post('/jobs/1/reach-out/search', {})

    def reveal(self, candidate=1):
        return self.post(f'/jobs/1/reach-out/reveal/{candidate}', {})

    def test_lookup_keeps_email_private_until_explicit_reveal_and_reopening_is_free(self):
        record = test_prospeo_contacts.record()
        with patch.object(prospeo_contacts, 'request_data', side_effect=[
            {'response': {'remaining_credits': 80}}, {'results': [record]}, record,
        ]) as provider:
            self.assertEqual(self.search().status_code, 200)
            self.assertEqual(self.search().status_code, 200)
            page = self.client.get('/jobs/1/reach-out')
            self.assertIn(b'Priya Sharma', page.data)
            self.assertIn(b'Technical Recruiter', page.data)
            self.assertNotIn(b'priya1@alpha.example', page.data)
            self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now), (5, 0))
            self.assertEqual(self.reveal(1000).status_code, 404)
            self.assertEqual(self.reveal().status_code, 200)
            self.assertEqual(self.reveal().status_code, 200)
            self.assertIn(b'priya1@alpha.example', self.client.get('/jobs/1/reach-out').data)
            self.assertEqual([call.args[0] for call in provider.call_args_list],
                             ['account-information', 'search-person', 'enrich-person'])
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 78)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now + timedelta(days=60)), (4, 0))

    def test_no_email_preserves_user_credit_and_cached_results_isolate_accounts(self):
        record = test_prospeo_contacts.record()
        with patch.object(prospeo_contacts, 'request_data', side_effect=[
            {'response': {'remaining_credits': 90}}, {'results': [record]}, None, record,
        ]) as provider:
            self.assertEqual(self.search().status_code, 200)
            self.assertEqual(self.reveal().status_code, 404)
            self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now), (5, 0))
            self.assertEqual(self.reveal().status_code, 200)
            self.second_user()
            with self.conn:
                self.conn.execute('UPDATE accounts SET email_verified=1 WHERE user_id=2')
            with self.client.session_transaction() as session:
                session['user_id'] = 2
            self.assertEqual(self.reveal().status_code, 404)
            self.assertEqual(self.search().status_code, 200)
            self.assertNotIn(b'priya1@alpha.example', self.client.get('/jobs/1/reach-out').data)
            self.assertEqual(self.reveal().status_code, 200)
            self.assertEqual(provider.call_count, 4)
        self.assertEqual(reach_out_packs.provider_budget(self.conn), 88)
        self.assertEqual(reach_out_packs.balances(self.conn, 2, self.now), (4, 0))

    def test_company_cap_and_global_budget_offer_waitlist(self):
        with patch.object(prospeo_contacts, 'request_data', side_effect=[
            {'response': {'remaining_credits': 1}}, {'results': [test_prospeo_contacts.record()]},
        ]) as provider:
            self.assertEqual(self.search().status_code, 200)
            self.assertEqual(self.reveal().status_code, 429)
            self.assertEqual(self.post('/jobs/2/reach-out/search', {}).status_code, 429)
            self.assertEqual(provider.call_count, 2)
        self.assertIn(b'out of provider credits', self.client.get('/reach-out/plans').data)
        for _ in range(2):
            self.assertEqual(self.post('/reach-out/waitlist', {}).status_code, 302)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM reach_out_waitlist').fetchone()[0], 1)

    def test_same_address_from_a_second_candidate_does_not_spend_a_second_credit(self):
        first, second = test_prospeo_contacts.record(1), test_prospeo_contacts.record(2)
        second['person']['email']['email'] = first['person']['email']['email']
        with patch.object(prospeo_contacts, 'request_data', side_effect=[
            {'response': {'remaining_credits': 80}}, {'results': [first, second]}, first, second,
        ]):
            self.assertEqual(self.search().status_code, 200)
            self.assertEqual(self.reveal(1).status_code, 200)
            self.assertEqual(self.reveal(2).status_code, 200)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now), (4, 0))

    def test_admin_topup_is_audited_idempotent_and_credits_only_the_signed_in_admin(self):
        path = '/admin/reach-out/top-up'
        payload = {'request_id': 'a' * 43, 'reveals': '7', 'searches': '3', 'account_id': '2'}
        self.second_user()
        self.assertIn(b'Add Reach Out credits to my account', self.client.get('/admin').data)
        self.assertEqual(self.client.post(path, data=payload).status_code, 403)
        for amounts in ({'reveals': '-1'}, {'searches': '101'}, {'reveals': '0', 'searches': '0'}):
            self.assertEqual(self.post(path, {**payload, **amounts}).status_code, 400)
        self.assertEqual(self.post(path, payload).status_code, 302)
        self.assertEqual(self.post(path, payload).status_code, 409)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now), (12, 4))
        self.assertEqual(reach_out_packs.balances(self.conn, 2, self.now), (5, 1))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM reach_out_pack_grants').fetchone()[0], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM admin_audit_log WHERE action='reach_out_admin_topup'").fetchone()[0], 1)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        self.assertEqual(self.post(path, dict(payload, request_id='b' * 43)).status_code, 403)

    def test_manual_grant_is_admin_only_and_payment_reference_is_unique(self):
        path = '/admin/reach-out/grant'
        payload = {'account_id': '1', 'payment_id': 'pay_Fixture', 'tier': '50', 'confirmed': 'yes'}
        self.assertEqual(self.client.post(path, data=payload).status_code, 403)
        self.assertEqual(self.post(path, dict(payload, confirmed='')).status_code, 400)
        self.assertEqual(self.post(path, payload).status_code, 302)
        self.assertEqual(self.post(path, payload).status_code, 409)
        self.assertEqual(reach_out_packs.balances(self.conn, 1, self.now), (55, 11))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM admin_audit_log WHERE action='reach_out_pack_grant'").fetchone()[0], 1)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        self.assertEqual(self.post(path, dict(payload, payment_id='pay_Other')).status_code, 403)

    def test_link_checkout_replaces_new_subscriptions(self):
        with patch.dict(os.environ, {'RAZORPAY_REACH_OUT_50_PAYMENT_LINK': 'https://pages.razorpay.com/fixture',
                                    'RAZORPAY_REACH_OUT_100_PAYMENT_LINK': 'https://rzp.io/rzp/fixture'}):
            page = self.client.get('/reach-out/plans')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'https://pages.razorpay.com/fixture', page.data)
        self.assertNotIn(b'https://rzp.io/rzp/fixture', page.data)
        self.assertEqual(self.post('/api/create-subscription', {}).status_code, 410)

    def test_jobs_meter_displays_saved_pack_balances(self):
        with self.conn:
            self.conn.execute('INSERT INTO reach_out_pack_grants VALUES (?,?,?,?)',
                              ('pay_Fixture', 1, 50, self.now.isoformat()))
        for path in ('/jobs', '/jobs?view=company'):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertIn(b'aria-label="Reach Out credits"', page.data)
                self.assertIn(b'Email reveals <b>55</b>', page.data)
                self.assertIn(b'Company searches <b>11</b>', page.data)
