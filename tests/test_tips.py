"""Offline checks for test-mode tips."""

import os
import unittest
from unittest.mock import patch

import requests

from backend import tips
from tests import test_reach_out_billing as billing


class TipTests(unittest.TestCase):
    seed_user = billing.AdminIntegrationTests.seed_user
    post = billing.AdminIntegrationTests.post

    def setUp(self):
        billing.AdminIntegrationTests.setUp(self)
        self.enterContext(patch.dict(os.environ, billing.BILLING_ENV))
        self.provider = self.enterContext(patch('backend.tips.provider_call'))
        self.assertEqual(self.client.get('/support').status_code, 200)
        self.link = {'id': 'plink_Test', 'amount': 5000, 'currency': 'INR',
                     'short_url': 'https://rzp.io/i/Example', 'status': 'created'}
        self.provider.return_value = self.link

    def test_payment(self):
        response = self.post('/support', {'amount': '50'})
        self.assertIn(b'Open Razorpay', response.data)
        self.assertIn(b'plink_Test', self.client.get('/support').data)
        self.assertEqual(self.provider.call_args.args[-1]['amount'], 5000)
        check = {'link': 'plink_Test'}
        self.assertIn(b'not confirmed', self.post('/support', check).data)
        self.link.update(status='paid', amount_paid=5000, payments=[
            dict(status='captured', amount=5000, payment_id='pay_Test')])
        for field, bad in [('currency', 'USD'), ('amount_paid', 1), ('id', 'plink_Other'),
                           ('payments', []), ('amount', 5100)]:
            with patch.dict(self.link, {field: bad}):
                self.assertIn(b'not confirmed', self.post('/support', check).data)
        result = self.post('/support', check)
        self.assertEqual(result.status_code, 303)
        self.assertIn(b'Thank you', self.client.get(result.location).data)
        self.assertNotIn(b'plink_Test', self.client.get('/support').data)
        self.provider.reset_mock()
        self.assertEqual(self.post('/support', check).status_code, 303)
        self.provider.assert_not_called()
        self.assertEqual(self.client.get('/admin/tips').data.count(b'pay_Test'), 1)

    def test_guards(self):
        self.assertEqual(self.client.post('/support').status_code, 403)
        for amount in ('', '49', '10001', '50.1', '-50', 'abc'):
            self.assertEqual(self.post('/support', {'amount': amount}).status_code, 400)
        with patch.dict(os.environ, RAZORPAY_KEY_ID='live'):
            self.assertEqual(self.post('/support', {'amount': '50'}).status_code, 503)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
            self.conn.execute("INSERT INTO test_tips(link_id,rupees) VALUES('plink_Other',100)")
        self.assertEqual(self.client.get('/admin/tips').status_code, 403)
        self.assertEqual(self.post('/support', {'link': 'plink_Other'}).status_code, 404)
        self.provider.assert_not_called()

    def test_provider_failures(self):
        self.link['short_url'] = 'https://rzp.io.example.org/'
        self.assertEqual(self.post('/support', {'amount': '50'}).status_code, 502)
        self.provider.side_effect = requests.Timeout()
        self.assertEqual(self.post('/support', {'amount': '10000'}).status_code, 502)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM test_tips').fetchone()[0], 0)


class LiveTipTests(unittest.TestCase):
    seed_user = billing.AdminIntegrationTests.seed_user
    post = billing.AdminIntegrationTests.post

    def test_live_checkout_uses_dedicated_keys_and_records(self):
        register = tips.register_routes
        with patch.object(tips, 'register_routes',
                          side_effect=lambda *args, **kwargs: register(*args, live=True)):
            billing.AdminIntegrationTests.setUp(self)
        with patch.dict(os.environ, billing.BILLING_ENV | {
            'LIVE_RAZORPAY_KEY_ID': 'rzp_live_fixture',
            'LIVE_RAZORPAY_KEY_SECRET': '',
        }), patch.object(tips, 'provider_call') as provider:
            self.assertIn(b'Live payments', self.client.get('/support').data)
            self.assertEqual(self.post('/support', {'amount': '50'}).status_code, 503)
            provider.assert_not_called()
            with patch.dict(os.environ, LIVE_RAZORPAY_KEY_SECRET='fixture'):
                provider.return_value = dict(id='plink_Live', amount=5000, currency='INR',
                                             short_url='https://rzp.io/i/Example', status='created')
                self.assertIn(b'Open Razorpay', self.post('/support', {'amount': '50'}).data)
                self.assertEqual(provider.call_args.args[2:4], ('rzp_live_fixture', 'fixture'))
                self.assertEqual(self.conn.execute('SELECT count(*) FROM test_tips').fetchone()[0], 0)
                provider.return_value.update(status='paid', amount_paid=5000, payments=[
                    dict(status='captured', amount=5000, payment_id='pay_Live')])
                result = self.post('/support', {'link': 'plink_Live'})
                self.assertEqual(result.status_code, 303)
                self.assertIn(b'Thank you', self.client.get(result.location).data)
                self.assertIn(b'pay_Live', self.client.get('/admin/tips').data)
