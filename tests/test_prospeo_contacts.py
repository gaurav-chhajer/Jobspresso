"""Offline Prospeo contract, credit, identity, and company-cache checks."""

import copy
import json
import logging
import os
import unittest
from unittest.mock import patch

import requests

from backend import contact_discovery as discovery, prospeo_contacts as prospeo
from tests import test_contact_discovery


ACCOUNT = {'error': False, 'response': {'current_plan': 'FREE', 'remaining_credits': 100}}


def record(index=1, role='Technical Recruiter'):
    return {'error': False, 'person': {
        'person_id': 'person' + str(index), 'full_name': 'Priya Sharma',
        'current_job_title': role, 'current_job_key': 'job' + str(index),
        'job_history': [{'title': role, 'company_id': 'company1', 'current': True,
                         'job_key': 'job' + str(index)}],
        'email': {'status': 'VERIFIED', 'revealed': True,
                  'verification_method': 'SMTP', 'email': 'priya' + str(index) + '@alpha.example'}},
        'company': {'company_id': 'company1', 'name': 'Alpha', 'domain': 'alpha.example',
                    'email_tech': {'domain': 'alpha.example'}}}


def response(status, value):
    result = requests.Response()
    result.status_code = status
    result._content = value if isinstance(value, bytes) else json.dumps(value).encode()
    result._content_consumed = True
    return result


class ProspeoTests(unittest.TestCase):
    def test_second_key_is_used_only_for_rate_limit_and_retained_for_this_lookup(self):
        for stage in ('account-information', 'search-person', 'enrich-person'):
            calls = []
            limited = False
            def api(endpoint, key, payload=None):
                nonlocal limited
                calls.append((endpoint, key, payload))
                if endpoint == stage and key == 'primary-fixture' and not limited:
                    limited = True
                    raise prospeo.ProspeoError('prospeo_rate_limit')
                if endpoint == 'account-information':
                    return ACCOUNT
                if endpoint == 'search-person':
                    return {'error': False, 'results': [record(1), record(2)]}
                return record(int(payload['data']['person_id'][-1]))
            with self.subTest(stage=stage), patch.dict(os.environ, {'PROSPEO_API_KEY_2': 'secondary-fixture'}), \
                    patch.object(prospeo, 'request_data', side_effect=api), patch.object(prospeo.time, 'sleep'):
                self.assertEqual(len(prospeo.contacts('Alpha', 'primary-fixture', discovery.hiring_role,
                    discovery.usable_person_address, logging.getLogger(__name__))), 2)
            first_secondary = next(i for i, call in enumerate(calls) if call[1] == 'secondary-fixture')
            self.assertTrue(all(call[1] == 'secondary-fixture' for call in calls[first_secondary:]))
            self.assertEqual(sum(endpoint == 'search-person' for endpoint, _, _ in calls),
                             2 if stage == 'search-person' else 1)

    def test_switch_preserves_previously_revealed_people_and_does_not_restart_search(self):
        limited = prospeo.ProspeoError('prospeo_rate_limit')
        with patch.dict(os.environ, {'PROSPEO_API_KEY_2': 'secondary-fixture'}), \
                patch.object(prospeo, 'request_data', side_effect=[ACCOUNT,
                    {'error': False, 'results': [record(1), record(2)]}, record(1), limited, ACCOUNT, record(2)]) as api, \
                patch.object(prospeo.time, 'sleep'):
            contacts = prospeo.contacts('Alpha', 'primary-fixture', discovery.hiring_role,
                                      discovery.usable_person_address, logging.getLogger(__name__))
        self.assertEqual(len(contacts), 2)
        self.assertEqual(sum(c.args[0] == 'search-person' for c in api.call_args_list), 1)
        self.assertEqual(api.call_args_list[3].args[2], api.call_args_list[5].args[2])

    def test_switch_is_bounded_and_does_not_apply_to_other_failures(self):
        for error in (prospeo.ProspeoError('prospeo_authentication'),
                      prospeo.ProspeoError('prospeo_credits_exhausted'), requests.Timeout()):
            with self.subTest(error=str(error)), patch.dict(os.environ, {'PROSPEO_API_KEY_2': 'secondary-fixture'}), \
                    patch.object(prospeo, 'request_data', side_effect=error) as api:
                with self.assertRaises(type(error)):
                    prospeo.contacts('Alpha', 'primary-fixture', discovery.hiring_role,
                                     discovery.usable_person_address, logging.getLogger(__name__))
                api.assert_called_once()
        for secondary, expected_calls in (('', 1), ('primary-fixture', 1), ('secondary-fixture', 2)):
            with self.subTest(secondary=secondary), patch.dict(os.environ, {'PROSPEO_API_KEY_2': secondary}), \
                    patch.object(prospeo, 'request_data', side_effect=prospeo.ProspeoError('prospeo_rate_limit')) as api:
                with self.assertRaisesRegex(prospeo.ProspeoError, 'prospeo_rate_limit'):
                    prospeo.contacts('Alpha', 'primary-fixture', discovery.hiring_role,
                                     discovery.usable_person_address, logging.getLogger(__name__))
                self.assertEqual(api.call_count, expected_calls)

    def test_second_key_plan_is_checked_before_repeating_search(self):
        with patch.dict(os.environ, {'PROSPEO_API_KEY_2': 'secondary-fixture'}), \
                patch.object(prospeo, 'request_data', side_effect=[ACCOUNT,
                    prospeo.ProspeoError('prospeo_rate_limit'),
                    {'error': False, 'response': {'current_plan': 'PAID', 'remaining_credits': 100}}]) as api:
            with self.assertRaisesRegex(prospeo.ProspeoError, 'free_plan_required'):
                prospeo.contacts('Alpha', 'primary-fixture', discovery.hiring_role,
                                 discovery.usable_person_address, logging.getLogger(__name__))
            self.assertEqual(api.call_count, 3)

    def run_lookup(self, records=None, enriched=None, credits=100, company='Alpha'):
        records = [record()] if records is None else records
        enriched = records if enriched is None else enriched
        account = copy.deepcopy(ACCOUNT)
        account['response']['remaining_credits'] = credits
        with patch.object(prospeo, 'request_data', side_effect=[
                account, {'error': False, 'results': records}, *enriched]) as api, \
                patch.object(prospeo.time, 'sleep') as sleep:
            contacts = prospeo.contacts(company, 'private-fixture', discovery.hiring_role,
                                       discovery.usable_person_address, logging.getLogger(__name__))
        return contacts, api, sleep

    def test_verified_named_current_contact_and_exact_request(self):
        contacts, api, _ = self.run_lookup()
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0]['email'], 'priya1@alpha.example')
        self.assertTrue(contacts[0]['evidence'].startswith(prospeo.EVIDENCE_PREFIX))
        self.assertIn('method: SMTP', contacts[0]['evidence'])
        self.assertEqual(api.call_args_list[1].args[2]['filters']['person_contact_details'], {'email': ['VERIFIED']})
        self.assertEqual(api.call_args_list[2].args[2], {
            'only_verified_email': True, 'enrich_mobile': False, 'data': {'person_id': 'person1'}})

    def test_free_plan_and_balance_are_checked_before_search(self):
        for details in ({'current_plan': 'STARTER', 'remaining_credits': 100},
                        {'current_plan': 'FREE', 'remaining_credits': 0},
                        {'current_plan': 'FREE', 'remaining_credits': 1},
                        {'current_plan': 'FREE', 'remaining_credits': True},
                        {'current_plan': 'FREE', 'remaining_credits': '100'}):
            with self.subTest(details=details), patch.object(prospeo, 'request_data', return_value={
                    'error': False, 'response': details}) as api:
                with self.assertRaises(prospeo.ProspeoError):
                    prospeo.contacts('Alpha', 'private-fixture', discovery.hiring_role,
                                     discovery.usable_person_address, logging.getLogger(__name__))
                api.assert_called_once()

    def test_five_reveal_cap_and_free_rate_spacing(self):
        contacts, api, sleep = self.run_lookup(records=[record(index) for index in range(8)])
        self.assertEqual(len(contacts), 5)
        self.assertEqual(api.call_count, 7)
        self.assertEqual(sleep.call_count, 4)
        contacts, api, _ = self.run_lookup(records=[record(1), record(2)], credits=2)
        self.assertEqual(len(contacts), 1)
        self.assertEqual(api.call_count, 3)

    def test_generic_masked_unverified_unrevealed_and_consumer_addresses_excluded(self):
        for change in (dict(email='careers@alpha.example'), dict(email='p***@alpha.example'),
                       dict(email='priya@gmail.com'), dict(status='UNAVAILABLE'),
                       dict(revealed=False), dict(verification_method='UNKNOWN'),
                       dict(email='priya@other.example')):
            enriched = record()
            enriched['person']['email'].update(change)
            with self.subTest(change=change):
                self.assertEqual(self.run_lookup(enriched=[enriched])[0], [])

    def test_email_domain_can_use_explicit_company_mail_domain(self):
        enriched = record()
        enriched['company']['email_tech']['domain'] = 'mail-alpha.example'
        enriched['person']['email']['email'] = 'priya@mail-alpha.example'
        self.assertEqual(len(self.run_lookup(enriched=[enriched])[0]), 1)

    def test_nielseniq_verified_niq_domain_is_accepted_with_alias_evidence(self):
        person = record()
        person['company'].update(name='NielsenIQ', domain='nielseniq.com', email_tech={'domain': 'nielseniq.com'})
        person['person']['email']['email'] = 'priya@niq.com'
        contacts, _, _ = self.run_lookup(records=[person], company='NielsenIQ')
        self.assertEqual(len(contacts), 1)
        self.assertIn('Approved NielsenIQ alternate email domain: niq.com', contacts[0]['evidence'])

    def test_nielseniq_alias_does_not_accept_other_domains_or_companies(self):
        for company, employer_domain, email_domain in (
                ('Alpha', 'nielseniq.com', 'niq.com'),
                ('NielsenIQ', 'other.example', 'niq.com'),
                ('NielsenIQ', 'nielseniq.com', 'notniq.com'),
                ('NielsenIQ', 'nielseniq.com', 'niq.com.other.example'),
                ('NielsenIQ', 'nielseniq.com', 'sub.niq.com')):
            person = record()
            person['company'].update(name=company, domain=employer_domain, email_tech={'domain': employer_domain})
            person['person']['email']['email'] = 'priya@' + email_domain
            with self.subTest(company=company, email_domain=email_domain):
                self.assertEqual(self.run_lookup(records=[person], company=company)[0], [])

    def test_nielseniq_alias_still_requires_verified_named_current_hiring_contact(self):
        for field, value in (('status', 'UNAVAILABLE'), ('revealed', False),
                             ('verification_method', 'UNKNOWN'), ('email', 'careers@niq.com')):
            person = record()
            person['company'].update(name='NielsenIQ', domain='nielseniq.com', email_tech={'domain': 'nielseniq.com'})
            person['person']['email']['email'] = 'priya@niq.com'
            person['person']['email'][field] = value
            with self.subTest(field=field):
                self.assertEqual(self.run_lookup(records=[person], company='NielsenIQ')[0], [])
        for role in ('Former Recruiter', 'Grievance Officer'):
            person = record(role=role)
            person['company'].update(name='NielsenIQ', domain='nielseniq.com', email_tech={'domain': 'nielseniq.com'})
            person['person']['email']['email'] = 'priya@niq.com'
            self.assertEqual(self.run_lookup(records=[person], company='NielsenIQ')[0], [])

    def test_ambiguous_companies_do_not_reveal_addresses(self):
        other = record(2)
        other['company']['company_id'] = 'different-company'
        other['person']['job_history'][0]['company_id'] = 'different-company'
        with patch.object(prospeo, 'request_data', side_effect=[ACCOUNT, {
                'error': False, 'results': [record(), other]}]) as api:
            with self.assertRaisesRegex(prospeo.ProspeoError, 'company_ambiguous'):
                prospeo.contacts('Alpha', 'private-fixture', discovery.hiring_role,
                                 discovery.usable_person_address, logging.getLogger(__name__))
            self.assertEqual(api.call_count, 2)

    def test_unnamed_former_legal_other_company_and_historical_jobs_excluded(self):
        records = []
        for role in ('Former Recruiter', 'Grievance Officer'):
            records.append(record(role=role))
        missing_name = record()
        missing_name['person']['full_name'] = None
        records.append(missing_name)
        old = record()
        old['person']['job_history'][0]['current'] = False
        records.append(old)
        wrong_company = record()
        wrong_company['company']['name'] = 'Other'
        records.append(wrong_company)
        wrong_job = record()
        wrong_job['person']['current_job_key'] = 'different-job'
        records.append(wrong_job)
        contacts, api, _ = self.run_lookup(records=records, enriched=[])
        self.assertEqual(contacts, [])
        self.assertEqual(api.call_count, 2)

    def test_enrichment_cannot_switch_identity_or_employer(self):
        for field, value in (('person_id', 'other-id'), ('full_name', 'Someone Else')):
            enriched = record()
            enriched['person'][field] = value
            self.assertEqual(self.run_lookup(enriched=[enriched])[0], [])
        enriched = record()
        enriched['company']['company_id'] = 'other-company'
        enriched['person']['job_history'][0]['company_id'] = 'other-company'
        self.assertEqual(self.run_lookup(enriched=[enriched])[0], [])

    def test_duplicate_ids_and_emails_do_not_duplicate_reveals_or_results(self):
        self.assertEqual(len(self.run_lookup(records=[record(), record()])[0]), 1)
        same_email = record(2)
        same_email['person']['email']['email'] = record()['person']['email']['email']
        self.assertEqual(len(self.run_lookup(records=[record(), same_email])[0]), 1)

    def test_recruiters_are_prioritized_before_founders(self):
        founder, recruiter = record(1, 'Founder'), record(2)
        contacts, api, _ = self.run_lookup(records=[founder, recruiter], enriched=[recruiter, founder])
        self.assertEqual(api.call_args_list[2].args[2]['data']['person_id'], 'person2')
        self.assertEqual(contacts[0]['role'], 'Technical Recruiter')

    def test_documented_empty_results_and_no_match_are_not_errors(self):
        for endpoint, code in (('search-person', 'NO_RESULTS'), ('enrich-person', 'NO_MATCH')):
            with patch.object(prospeo.requests, 'request', return_value=response(400, {
                    'error': True, 'error_code': code})):
                self.assertIsNone(prospeo.request_data(endpoint, 'private-fixture', {}))
        self.assertEqual(self.run_lookup(enriched=[None])[0], [])

    def test_credentials_remain_in_header_and_redirects_are_disabled(self):
        with patch.object(prospeo.requests, 'request', return_value=response(200, ACCOUNT)) as request:
            self.assertEqual(prospeo.account('private-fixture'), 100)
        self.assertEqual(request.call_args.args, ('GET', prospeo.API_URL + 'account-information'))
        self.assertEqual(request.call_args.kwargs['headers']['X-KEY'], 'private-fixture')
        self.assertFalse(request.call_args.kwargs['allow_redirects'])
        self.assertNotIn('private-fixture', request.call_args.args[1])

    def test_malformed_oversized_rate_limit_and_auth_failures_are_safe(self):
        cases = [(200, b'not JSON'), (200, {'error': 'false'}),
                 (200, {'error': True, 'error_code': []}),
                 (200, b'x' * (prospeo.MAX_BYTES + 1)), (429, b'secret body'),
                 (400, {'error': True, 'error_code': 'INVALID_API_KEY'}), (302, b''),
                 (500, b'secret body')]
        for status, body in cases:
            with self.subTest(status=status), patch.object(prospeo.requests, 'request',
                    return_value=response(status, body)):
                with self.assertRaises(prospeo.ProspeoError) as caught:
                    prospeo.request_data('search-person', 'private-fixture', {})
                self.assertNotIn('secret', str(caught.exception))

    def test_timeouts_propagate_with_safe_route_diagnostic(self):
        with patch.object(prospeo.requests, 'request', side_effect=requests.Timeout):
            with self.assertRaises(requests.Timeout):
                prospeo.account('private-fixture')
        self.assertEqual(discovery.search_failure_code(requests.Timeout()), 'service_timeout')

    def test_prospeo_takes_priority_without_search_or_gemini(self):
        with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture', 'HUNTER_API_KEY': 'unused'}), \
                patch.object(prospeo, 'contacts', return_value=[]) as contacts, \
                patch.object(discovery, 'search_results') as search, \
                patch.object(discovery.hunter_contacts, 'candidates') as hunter:
            self.assertEqual(discovery.discover('Alpha', logging.getLogger(__name__)), ([], 0))
            contacts.assert_called_once()
            search.assert_not_called()
            hunter.assert_not_called()


class ProspeoAdminTests(unittest.TestCase):
    setUp = test_contact_discovery.AdminContactTests.setUp
    seed_user = test_contact_discovery.AdminContactTests.seed_user
    post = test_contact_discovery.AdminContactTests.post

    def test_company_cache_reused_for_signed_in_users(self):
        with self.conn:
            self.conn.execute('UPDATE jobs SET company_id=1 WHERE id=2')
        contact = dict(test_contact_discovery.CONTACT, source_url=prospeo.SOURCE_URL,
                       evidence=prospeo.EVIDENCE_PREFIX + 'VERIFIED; method: SMTP')
        with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture'}), \
                patch.object(prospeo, 'contacts', return_value=[contact]) as provider:
            self.post('/jobs/1/reach-out/contacts', {'retry': 'yes'})
            self.post('/jobs/2/reach-out/contacts', {'retry': 'yes'})
            provider.assert_called_once()
            page = self.client.get('/admin/jobs/2/contact-preview')
            self.assertIn(b'Prospeo verification:', page.data)
            self.assertIn(b"provider's verification method", page.data)
            with self.conn:
                self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
            self.assertEqual(self.client.get('/admin/jobs/1/contact-preview').status_code, 403)
            self.assertEqual(self.client.get('/jobs/1/reach-out').status_code, 200)
            self.assertEqual(self.post('/jobs/1/reach-out/contacts', {}).status_code, 403)
            provider.assert_called_once()

    def test_provider_error_is_persisted_without_raw_content(self):
        with patch.dict(os.environ, {'PROSPEO_API_KEY': 'private-fixture'}), \
                patch.object(prospeo, 'contacts', side_effect=prospeo.ProspeoError('prospeo_credits_exhausted')):
            self.post('/jobs/1/reach-out/contacts', {})
        self.assertEqual(self.conn.execute('SELECT error_code FROM company_contact_searches').fetchone()[0],
                         'prospeo_credits_exhausted')
        self.assertIn(b'insufficient free credits', self.client.get('/admin/jobs/1/contact-preview').data)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
