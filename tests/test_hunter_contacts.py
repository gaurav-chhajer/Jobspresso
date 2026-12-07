"""Offline Hunter contract, budget, and evidence-boundary checks."""

import copy
import json
import logging
import unittest
from unittest.mock import MagicMock, patch

import requests

from backend import contact_discovery, hunter_contacts


ACCOUNT = {'plan_name': 'Free', 'requests': {'credits': {'remaining': 50}}}
DOMAINS = [{'domain': 'alpha.example', 'company_name': 'Alpha'}]
PERSON = dict(first_name='Priya', last_name='Sharma', position='Technical recruiter',
              value='priya@alpha.example', type='personal', provenance='found',
              verification={'status': 'valid'}, sources=[{
                  'uri': 'https://alpha.example/team', 'still_on_page': True}])
DATA = dict(domain='alpha.example', disposable=False, webmail=False,
            accept_all=False, emails=[PERSON])


class HunterTests(unittest.TestCase):
    def candidates(self, account=None, domains=None, data=None):
        with patch.object(hunter_contacts, 'request_data', side_effect=[
                ACCOUNT if account is None else account,
                DOMAINS if domains is None else domains,
                DATA if data is None else data]) as request:
            result = hunter_contacts.candidates('Alpha', 'private-test-fixture',
                contact_discovery.hiring_role, contact_discovery.usable_person_address)
        return result, request

    def test_valid_candidates_and_filtered_request(self):
        result, request = self.candidates()
        self.assertEqual(list(result), ['priya@alpha.example'])
        self.assertEqual(request.call_args.args[2]['provenance'], 'found')
        self.assertEqual(request.call_args.args[2]['verification_status'], 'valid')
        self.assertEqual(request.call_args.args[2]['limit'], 10)

    def test_paid_plan_and_exhausted_or_invalid_quota_stop_before_search(self):
        for account in ({'plan_name': 'Growth'},
                        dict(ACCOUNT, requests={'credits': {'remaining': 0}}),
                        dict(ACCOUNT, requests={'credits': {'remaining': '50'}}),
                        dict(ACCOUNT, requests={'credits': {'remaining': float('nan')}})):
            with self.subTest(account=account), self.assertRaises(hunter_contacts.HunterError):
                self.candidates(account=account)

    def test_legacy_separate_search_quota(self):
        result, _ = self.candidates(account=dict(ACCOUNT, requests={'searches': {'remaining': 2}}))
        self.assertTrue(result)

    def test_legacy_http_source_is_read_only_over_tls(self):
        person = dict(PERSON, sources=[{'uri': 'http://alpha.example/team', 'still_on_page': True}])
        result, _ = self.candidates(data=dict(DATA, emails=[person]))
        self.assertEqual(result['priya@alpha.example']['urls'], ['https://alpha.example/team'])

    def test_ambiguous_or_different_company_rejected(self):
        for domains in (DOMAINS * 2, [{'domain': 'wrong.example', 'company_name': 'Alpha Other'}]):
            with self.subTest(domains=domains), self.assertRaises(hunter_contacts.HunterError):
                self.candidates(domains=domains)
        self.assertEqual(self.candidates(domains=[])[0], {})

    def test_unconfirmed_or_unrelated_candidates_excluded(self):
        changes = [dict(provenance='inferred'), dict(provenance='previously_found'),
                   dict(verification={'status': 'accept_all'}), dict(verification={'status': 'unknown'}),
                   dict(type='generic'), dict(first_name=None), dict(position='Grievance Officer'),
                   dict(position='Former recruiter'), dict(value='jobs@alpha.example'),
                   dict(value='p****@alpha.example'), dict(value='priya@other.example'),
                   dict(sources=[{'uri': 'https://alpha.example/team', 'still_on_page': False}])]
        for change in changes:
            with self.subTest(change=change):
                self.assertEqual(self.candidates(data=dict(DATA, emails=[dict(PERSON, **change)]))[0], {})

    def test_catch_all_webmail_disposable_and_other_domain_excluded(self):
        for change in (dict(accept_all=True), dict(webmail=True), dict(disposable=True),
                       dict(domain='other.example')):
            self.assertEqual(self.candidates(data=dict(DATA, **change))[0], {})

    def test_http_and_payload_errors_are_safe(self):
        for status, body in ((401, b'private provider content'), (302, b''),
                             (200, b'not json'), (200, b'{"errors":[]}'),
                             (200, b'x' * (1024 * 1024 + 1))):
            response = MagicMock()
            response.__enter__.return_value = response
            response.status_code = status
            response.iter_content.return_value = [body]
            with patch.object(hunter_contacts.requests, 'get', return_value=response) as get:
                with self.assertRaises(hunter_contacts.HunterError) as caught:
                    hunter_contacts.request_data('account', 'private-test-fixture')
                self.assertNotIn('private', str(caught.exception))
                self.assertNotIn('api_key', get.call_args.kwargs.get('params') or {})
                self.assertEqual(get.call_args.kwargs['headers']['X-API-KEY'], 'private-test-fixture')
                self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_timeouts_propagate(self):
        with patch.object(hunter_contacts.requests, 'get', side_effect=requests.Timeout):
            with self.assertRaises(requests.Timeout):
                hunter_contacts.request_data('account', 'private-test-fixture')

    def test_no_provider_contact_is_saved_without_public_evidence(self):
        approved, _ = self.candidates()
        with patch.dict('os.environ', {'HUNTER_API_KEY': 'private-test-fixture'}), \
                patch.object(hunter_contacts, 'candidates', return_value=approved), \
                patch.object(contact_discovery, 'search_results') as search, \
                patch.object(contact_discovery, 'read_page', return_value=(
                    'https://alpha.example/team', 'No email is published here')):
            self.assertEqual(contact_discovery.discover('Alpha', logging.getLogger(__name__)), ([], 1))
            search.assert_not_called()

    def test_provider_valid_address_must_match_fetched_named_evidence(self):
        approved, _ = self.candidates()
        entry = dict(name='Priya Sharma', role='Technical recruiter', email='priya@alpha.example',
                     evidence='Priya Sharma Technical recruiter priya@alpha.example', source_id=0)
        with patch.dict('os.environ', {'HUNTER_API_KEY': 'private-test-fixture'}), \
                patch.object(hunter_contacts, 'candidates', return_value=approved), \
                patch.object(contact_discovery, 'read_page', return_value=(
                    'https://alpha.example/team', entry['evidence'])), \
                patch.object(contact_discovery.recruiter_ai, 'generate', return_value={'contacts': [entry]}):
            contacts, pages = contact_discovery.discover('Alpha', logging.getLogger(__name__))
            self.assertEqual(len(contacts), 1)
            self.assertEqual(pages, 1)
            changed = copy.deepcopy(approved)
            changed['priya@alpha.example']['name'] = 'Another Person'
            with patch.object(hunter_contacts, 'candidates', return_value=changed):
                self.assertEqual(contact_discovery.discover('Alpha', logging.getLogger(__name__))[0], [])


if __name__ == '__main__':
    unittest.main()
