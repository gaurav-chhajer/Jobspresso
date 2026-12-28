"""Offline Razorpay signature, renewal and Reach Out access tests."""

import hmac
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import requests

from backend import accounts, reach_out_packs
from backend.reach_out_billing import period
from tests.test_admin_integration import AdminIntegrationTests, NOW


BILLING_ENV = {
    'RAZORPAY_KEY_ID': 'rzp_test_fixture',
    'RAZORPAY_KEY_SECRET': 'test-api-signing-key',
    'RAZORPAY_WEBHOOK_SECRET': 'test-webhook-signing-key',
}


class ReachOutBillingTests(unittest.TestCase):
    seed_user = AdminIntegrationTests.seed_user
    post = AdminIntegrationTests.post
    second_user = AdminIntegrationTests.second_user

    def setUp(self):
        AdminIntegrationTests.setUp(self)
        self.enterContext(patch.dict(os.environ, BILLING_ENV))
        self.client.get('/reach-out/plans')

    def api(self, url, payload):
        with self.client.session_transaction() as session:
            token = session['csrf']
        return self.client.post(url, json=payload, headers={'X-CSRF-Token': token})

    def seed_existing_subscription(self):
        with self.conn:
            self.conn.execute("""INSERT INTO reach_out_subscriptions
                (id,user_id,plan_id,allowance,checkout_expires) VALUES ('sub_Test',1,'plan_Fifty',50,?)""",
                (int((NOW + timedelta(minutes=30)).timestamp()),))

    def webhook(self, event, *, valid=True):
        data = json.dumps(event).encode()
        signature = hmac.digest(BILLING_ENV['RAZORPAY_WEBHOOK_SECRET'].encode(), data, 'sha256').hex()
        return self.app.test_client().post('/api/razorpay/webhook', data=data, content_type='application/json',
                                           headers={'X-Razorpay-Signature': signature if valid else '0' * 64})

    def charge(self, stamp, payment_id='pay_First', amount=20000):
        return {'event': 'subscription.charged', 'payload': {
            'subscription': {'entity': {
                'id': 'sub_Test', 'plan_id': 'plan_Fifty', 'current_start': int(stamp.timestamp()),
                'current_end': int((stamp + timedelta(days=30)).timestamp()),
            }},
            'payment': {'entity': {'id': payment_id, 'amount': amount, 'status': 'captured', 'currency': 'INR'}},
        }}

    def test_new_subscriptions_are_disabled(self):
        guest = self.app.test_client()
        self.assertEqual(guest.post('/api/create-subscription', json={'tier': 50}).status_code, 401)
        self.assertEqual(self.client.post('/api/create-subscription', json={'tier': 50}).status_code, 403)
        with patch('backend.reach_out_billing.provider_call') as provider:
            self.assertEqual(self.api('/api/create-subscription', {'tier': 50}).status_code, 410)
            provider.assert_not_called()
        page = self.client.get('/reach-out/plans')
        self.assertNotIn(b'https://checkout.razorpay.com/v1/checkout.js', page.data)
        self.assertNotIn(BILLING_ENV['RAZORPAY_KEY_SECRET'].encode(), page.data)

    def test_pack_checkout_fulfills_each_paid_link_once_for_its_owner(self):
        self.second_user()
        checkout = '/reach-out/checkout'
        with patch('backend.reach_out_billing.provider_call') as provider:
            self.assertEqual(self.client.post(checkout, data={'tier': '50'}).status_code, 403)
            self.assertEqual(self.post(checkout, {'tier': '99'}).status_code, 400)
            provider.assert_not_called()

        for tier, amount in ((50, 20000), (100, 30000)):
            link_id, payment_id = f'plink_Test{tier}', f'pay_Test{tier}'

            def create_link(_method, _path, _key, _secret, payload):
                self.assertEqual(payload['amount'], amount)
                self.assertFalse(payload['accept_partial'])
                self.assertEqual(payload['callback_url'], 'https://jobspresso.pages.dev/reach-out/plans')
                self.assertEqual(payload['callback_method'], 'get')
                return {'id': link_id, 'reference_id': payload['reference_id'],
                        'short_url': f'https://rzp.io/rzp/fixture{tier}'}

            with patch('backend.reach_out_billing.provider_call', side_effect=create_link):
                response = self.post(checkout, {'tier': str(tier), 'user_id': '2'})
            self.assertEqual(response.status_code, 200)
            self.assertIn(f'href="https://rzp.io/rzp/fixture{tier}"'.encode(), response.data)
            self.assertIn(b'window.location.replace(', response.data)
            self.assertIn("form-action 'self' https://accounts.google.com;",
                          response.headers['Content-Security-Policy'])
            order = self.conn.execute('SELECT * FROM reach_out_pack_checkouts WHERE link_id=?',
                                      (link_id,)).fetchone()
            self.assertEqual(order['user_id'], 1)
            balance = reach_out_packs.balances(self.conn, 1, NOW)
            returned = self.client.get('/reach-out/plans', query_string={
                'razorpay_payment_link_id': link_id, 'razorpay_payment_id': payment_id,
                'razorpay_payment_link_status': 'paid',
            })
            self.assertEqual(returned.status_code, 302)
            self.assertEqual(returned.location, '/reach-out/plans')
            self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), balance)
            payment = {'id': payment_id, 'amount': amount - 1, 'status': 'captured', 'currency': 'INR'}
            event = {'event': 'payment_link.paid', 'payload': {
                'payment_link': {'entity': {'id': link_id, 'reference_id': order['reference_id'],
                    'status': 'paid', 'amount': amount, 'amount_paid': amount, 'currency': 'INR'}},
                'payment': {'entity': payment},
            }}
            self.assertEqual(self.webhook(event, valid=False).status_code, 400)
            self.assertEqual(self.webhook(event).status_code, 400)
            payment['amount'] = amount
            self.assertEqual(self.webhook(event).status_code, 200)
            self.assertEqual(self.webhook(event).status_code, 200)

        self.assertEqual(reach_out_packs.balances(self.conn, 1, NOW), (155, 31))
        self.assertEqual(reach_out_packs.balances(self.conn, 2, NOW), (5, 1))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM reach_out_pack_grants').fetchone()[0], 2)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        with patch('backend.reach_out_billing.provider_call') as provider:
            self.assertEqual(self.post(checkout, {'tier': '50'}).status_code, 503)
            provider.assert_not_called()

    def test_beta_gate_blocks_outreach_and_preserves_existing_billing(self):
        self.seed_existing_subscription()
        self.app.config['REACH_OUT_ENABLED'] = False
        self.enterContext(patch.dict(os.environ, {
            'RAZORPAY_REACH_OUT_50_PAYMENT_LINK': 'https://pages.razorpay.com/test-pack',
        }))
        jobs = self.client.get('/jobs?job=1')
        self.assertEqual(jobs.status_code, 200)
        self.assertNotIn(b'id="jd-reach-h"', jobs.data)
        self.assertEqual(self.client.get('/jobs/1/reach-out').status_code, 404)
        for path in ('/jobs/1/reach-out/contacts', '/jobs/1/reach-out/search',
                     '/jobs/1/reach-out/reveal/1', '/jobs/1/reach-out/draft',
                     '/reach-out/checkout', '/reach-out/waitlist', '/api/create-subscription'):
            with self.subTest(path=path):
                self.assertEqual(self.api(path, {}).status_code, 404)
        plans = self.client.get('/reach-out/plans')
        self.assertEqual(plans.status_code, 200)
        self.assertNotIn(b'pages.razorpay.com/test-pack', plans.data)
        self.assertNotIn(b'Join the Reach Out waitlist', plans.data)
        self.assertIn(b'data-cancel-subscription', plans.data)
        self.assertEqual(self.api('/api/verify-payment', {}).status_code, 400)
        self.assertEqual(self.webhook(self.charge(NOW)).status_code, 200)
        with patch('backend.reach_out_billing.provider_call', return_value={'status': 'cancelled'}):
            self.assertEqual(self.api('/api/cancel-subscription', {}).status_code, 200)

    def test_provider_auth_and_timeout_are_safe(self):
        self.seed_existing_subscription()
        reply = requests.Response()
        reply.status_code = 401
        for error, status in ((requests.HTTPError(response=reply), 401), (requests.Timeout(), 500)):
            with self.subTest(status=status), patch('backend.reach_out_billing.provider_call', side_effect=error):
                self.assertEqual(self.api('/api/cancel-subscription', {}).status_code, status)
        self.assertEqual(self.conn.execute('SELECT closed FROM reach_out_subscriptions').fetchone()[0], 0)

    def test_signature_verification_is_owned_and_does_not_grant_allowance(self):
        self.seed_existing_subscription()
        payload = {'razorpay_subscription_id': 'sub_Test', 'razorpay_payment_id': 'pay_First',
                   'razorpay_signature': '0' * 64}
        self.assertEqual(self.api('/api/verify-payment', {}).status_code, 400)
        self.assertEqual(self.api('/api/verify-payment', payload).status_code, 400)
        payload['razorpay_signature'] = hmac.digest(
            BILLING_ENV['RAZORPAY_KEY_SECRET'].encode(), b'pay_First|sub_Test', 'sha256').hex()
        self.assertEqual(self.api('/api/verify-payment', payload).json, {'success': True})
        self.second_user()
        with self.conn:
            self.conn.execute('UPDATE accounts SET email_verified=1 WHERE user_id=2')
        with self.client.session_transaction() as session:
            session['user_id'] = 2
        self.assertEqual(self.api('/api/verify-payment', payload).status_code, 400)
        self.assertEqual(period(self.conn, 1, NOW)[1], 5)

    def test_paid_periods_are_granted_only_for_valid_captured_charges_and_renew(self):
        self.seed_existing_subscription()
        first = self.charge(NOW)
        self.assertEqual(self.webhook(first, valid=False).status_code, 400)
        self.assertEqual(self.webhook(self.charge(NOW, amount=100)).status_code, 400)
        self.assertEqual(period(self.conn, 1, NOW)[1], 5)
        self.assertEqual(self.webhook(first).status_code, 200)
        self.assertEqual(self.webhook(first).status_code, 200)
        first_period, allowance = period(self.conn, 1, NOW)
        self.assertEqual(allowance, 50)
        self.assertEqual(period(self.conn, 2, NOW)[1], 5)
        renewal = NOW + timedelta(days=30)
        self.assertEqual(period(self.conn, 1, renewal)[1], 5)
        self.assertEqual(self.webhook(self.charge(renewal, 'pay_Second')).status_code, 200)
        self.assertEqual(self.webhook(first).status_code, 200)
        self.assertNotEqual(period(self.conn, 1, renewal)[0], first_period)
        self.assertEqual(period(self.conn, 1, renewal)[1], 50)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM reach_out_paid_periods').fetchone()[0], 2)

    def test_cancellation_schedules_renewal_stop_and_preserves_paid_access(self):
        self.seed_existing_subscription()
        self.assertEqual(self.webhook(self.charge(NOW)).status_code, 200)
        with patch('backend.reach_out_billing.provider_call', side_effect=[
            {'status': 'active'}, {'status': 'active', 'has_scheduled_changes': True},
        ]) as provider:
            self.assertEqual(self.api('/api/cancel-subscription', {}).status_code, 200)
        self.assertEqual(provider.call_args.args[-1], {'cancel_at_cycle_end': True})
        with patch('backend.reach_out_billing.provider_call') as provider:
            self.assertEqual(self.api('/api/cancel-subscription', {}).status_code, 200)
            provider.assert_not_called()
        self.assertEqual(self.webhook({'event': 'subscription.cancelled', 'payload': {
            'subscription': {'entity': {'id': 'sub_Test'}},
        }}).status_code, 200)
        self.assertEqual(period(self.conn, 1, NOW)[1], 50)
        self.assertEqual(period(self.conn, 1, NOW + timedelta(days=30))[1], 5)

    def test_account_deletion_cannot_orphan_a_subscription(self):
        self.seed_existing_subscription()
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        with self.assertRaisesRegex(ValueError, 'Cancel your Reach Out subscription'):
            accounts.delete_user_data(self.conn, 1, self.database.parent)
