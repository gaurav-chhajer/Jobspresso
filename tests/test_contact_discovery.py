"""Offline evidence, access, and company reuse checks for admin discovery."""

import socket
import json
import unittest
from unittest.mock import patch

from backend import contact_discovery
from tests import test_admin_integration


CONTACT = dict(name='Priya Sharma', role='Technical recruiter', email='priya@alpha.example',
               source_url='https://alpha.example/team', evidence='Priya Sharma Technical recruiter priya@alpha.example')


class EvidenceTests(unittest.TestCase):
    def test_masked_and_template_addresses_are_rejected(self):
        for address in ('p****@alpha.example', 'priya?@alpha.example',
                        'first.last@alpha.example', 'priya..sharma@alpha.example'):
            entry = dict(CONTACT, email=address, source_id=0,
                         evidence=f'Priya Sharma Technical recruiter {address}')
            with self.subTest(address=address), self.assertRaises(ValueError):
                contact_discovery.validate_contacts({'contacts': [entry]}, {
                    0: dict(url=CONTACT['source_url'], text=entry['evidence'])})

    def test_explicit_former_roles_are_excluded(self):
        entry = dict(CONTACT, role='Former Technical Recruiter', source_id=0,
                     evidence='Priya Sharma Former Technical Recruiter priya@alpha.example')
        self.assertEqual(contact_discovery.validate_contacts({'contacts': [entry]}, {
            0: dict(url=CONTACT['source_url'], text=entry['evidence'])}), [])

    def test_named_grievance_contact_is_excluded_from_hiring_results(self):
        entry = dict(CONTACT, role='Grievance Officer', source_id=0,
                     evidence='Priya Sharma Grievance Officer priya@alpha.example')
        self.assertEqual(contact_discovery.validate_contacts({'contacts': [entry]}, {
            0: dict(url=CONTACT['source_url'], text=entry['evidence'])}), [])

    def test_role_must_be_in_the_same_evidence_passage(self):
        entry = dict(CONTACT, source_id=0, evidence='Priya Sharma priya@alpha.example')
        with self.assertRaises(ValueError):
            contact_discovery.validate_contacts({'contacts': [entry]}, {
                0: dict(url=CONTACT['source_url'], text='Technical recruiter. ' + entry['evidence'])})

    def test_person_follow_up_precedes_restricted_profiles(self):
        result = dict(url='https://www.linkedin.com/in/priya',
                      text='Priya Sharma Technical recruiter at Alpha')
        model_contact = dict(CONTACT, source_id=0)
        with patch('backend.contact_discovery.search_results', return_value=[result]), \
                patch('backend.contact_discovery.search', return_value=[CONTACT['source_url']]) as search, \
                patch('backend.contact_discovery.read_page', side_effect=lambda url, deadline: (url, CONTACT['evidence'])) as reader, \
                patch('backend.contact_discovery.recruiter_ai.generate', side_effect=[
                    {'people': [{'name': 'Priya Sharma', 'source_id': 0}]}, {'contacts': [model_contact]}]):
            import logging
            contacts, pages = contact_discovery.discover('Alpha', logging.getLogger(__name__))
        search.assert_called_once_with('"Priya Sharma" "Alpha" email contact')
        self.assertEqual(reader.call_args_list[0].args[0], CONTACT['source_url'])
        self.assertEqual(contacts, [CONTACT])
        self.assertEqual(pages, 2)

    def test_search_snippet_alone_cannot_supply_saved_email_evidence(self):
        result = dict(url=CONTACT['source_url'], text=CONTACT['evidence'])
        with patch('backend.contact_discovery.search_results', return_value=[result]), \
                patch('backend.contact_discovery.search', return_value=[CONTACT['source_url']]), \
                patch('backend.contact_discovery.read_page', return_value=(CONTACT['source_url'], 'Public company page without contact details')), \
                patch('backend.contact_discovery.recruiter_ai.generate', return_value={
                    'people': [{'name': 'Priya Sharma', 'source_id': 0}]}) as generate:
            import logging
            contacts, pages = contact_discovery.discover('Alpha', logging.getLogger(__name__))
        self.assertEqual(contacts, [])
        self.assertEqual(pages, 1)
        generate.assert_called_once()

    def test_invented_person_names_are_rejected_before_follow_up(self):
        with patch('backend.contact_discovery.recruiter_ai.generate', return_value={
                'people': [{'name': 'Someone Else', 'source_id': 0}]}):
            with self.assertRaises(ValueError):
                contact_discovery.identify_people('Alpha', [dict(url=CONTACT['source_url'], text=CONTACT['evidence'])])

    def test_search_accepts_a_real_requests_response(self):
        import requests
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'results': [{'url': CONTACT['source_url']}]}).encode()
        response._content_consumed = True
        with patch('backend.contact_discovery.requests.get', return_value=response):
            self.assertEqual(contact_discovery.search('Alpha recruiter'), [CONTACT['source_url']])

    def test_requires_exact_evidence_from_a_fetched_page(self):
        entry = dict(CONTACT, source_id=0)
        sources = {0: dict(url=CONTACT['source_url'], text=CONTACT['evidence'])}
        self.assertEqual(contact_discovery.validate_contacts({'contacts': [entry]}, sources)[0], CONTACT)
        for field, value in [('name', 'Someone Else'), ('email', 'invented@alpha.example'),
                             ('evidence', 'An invented quotation'), ('source_id', 1)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                contact_discovery.validate_contacts({'contacts': [dict(entry, **{field: value})]}, sources)
        self.assertEqual(contact_discovery.validate_contacts({'contacts': []}, sources), [])

    def test_private_dns_and_unsafe_urls_are_rejected(self):
        for url in ('http://example.com', 'https://user:password@example.com', 'https://example.com:8443'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                contact_discovery.public_destination(url)
        with patch('socket.getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]):
            with self.assertRaises(ValueError):
                contact_discovery.public_destination('https://example.com')

    def test_generic_inbox_and_unpublished_role_are_rejected(self):
        for address, role in [('careers@alpha.example', 'Technical recruiter'),
                              (CONTACT['email'], 'Invented role')]:
            entry = dict(CONTACT, email=address, role=role, source_id=0)
            evidence = CONTACT['evidence'].replace(CONTACT['email'], address)
            entry['evidence'] = evidence
            with self.subTest(address=address), self.assertRaises(ValueError):
                contact_discovery.validate_contacts({'contacts': [entry]},
                    {0: dict(url=CONTACT['source_url'], text=evidence)})


class AdminContactTests(unittest.TestCase):
    setUp = test_admin_integration.AdminIntegrationTests.setUp
    seed_user = test_admin_integration.AdminIntegrationTests.seed_user
    post = test_admin_integration.AdminIntegrationTests.post

    def test_provider_quota_failure_is_reported_without_raw_details(self):
        import requests
        from backend.gemini_resume import ProviderResponseError
        response = requests.Response()
        response.status_code = 429
        error = ProviderResponseError(response, 'private provider detail')
        with patch('backend.contact_discovery.discover', side_effect=error):
            self.post('/jobs/1/reach-out/contacts', {})
        self.assertEqual(self.conn.execute('SELECT error_code FROM company_contact_searches').fetchone()[0], 'gemini_http_429')
        page = self.client.get('/admin/jobs/1/contact-preview')
        self.assertIn(b'quota or rate limit', page.data)
        self.assertNotIn(b'private provider detail', page.data)

    def test_evidence_rejection_is_reported_as_a_confirmation_failure(self):
        with patch('backend.contact_discovery.discover', side_effect=ValueError('Contact lacks exact published evidence')):
            self.post('/jobs/1/reach-out/contacts', {})
        self.assertEqual(self.conn.execute('SELECT error_code FROM company_contact_searches').fetchone()[0], 'contact_evidence_rejected')
        self.assertIn(b'failed the published-evidence checks', self.client.get('/admin/jobs/1/contact-preview').data)

    def test_unrelated_older_contact_does_not_block_a_hiring_search(self):
        with self.conn:
            self.conn.execute('''INSERT INTO company_contacts(company_id,name,role,email,source_url,evidence,found_at)
                VALUES(1,?,'Grievance Officer',?,?,?,'2026-01-01T00:00:00+00:00')''',
                (CONTACT['name'], CONTACT['email'], CONTACT['source_url'], CONTACT['evidence']))
        with patch('backend.contact_discovery.discover', return_value=([CONTACT], 1)) as discover:
            self.post('/jobs/1/reach-out/contacts', {'retry': 'yes'})
            discover.assert_called_once()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT role FROM company_contacts').fetchone()[0], CONTACT['role'])

    def test_company_reused_across_jobs_and_get_does_not_search(self):
        with self.conn:
            self.conn.execute('UPDATE jobs SET company_id=1 WHERE id=2')
        with patch('backend.contact_discovery.discover', return_value=([CONTACT], 3)) as discover:
            self.assertEqual(self.client.get('/admin/jobs/1/contact-preview').status_code, 200)
            discover.assert_not_called()
            self.assertEqual(self.post('/admin/jobs/1/contacts', {}).status_code, 302)
            response = self.client.get('/admin/jobs/2/contact-preview')
            self.assertIn(b'priya@alpha.example', response.data)
            self.post('/admin/jobs/2/contacts', {})
            discover.assert_called_once()
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 1)

    def test_admin_and_csrf_required(self):
        with patch('backend.contact_discovery.discover') as discover:
            self.assertEqual(self.client.post('/admin/jobs/1/contacts').status_code, 403)
            with self.conn:
                self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
            self.assertEqual(self.client.get('/admin/jobs/1/contact-preview').status_code, 403)
            self.assertEqual(self.post('/admin/jobs/1/contacts', {}).status_code, 403)
            discover.assert_not_called()

    def test_failure_can_be_retried_and_empty_results_are_cached(self):
        with patch('backend.contact_discovery.discover', side_effect=ValueError('Unavailable')):
            self.post('/admin/jobs/1/contacts', {})
        self.assertEqual(self.conn.execute('SELECT status FROM company_contact_searches').fetchone()[0], 'failed')
        with patch('backend.contact_discovery.discover', return_value=([], 2)) as discover:
            self.post('/admin/jobs/1/contacts', {})
            self.post('/admin/jobs/1/contacts', {})
            discover.assert_called_once()
            self.post('/admin/jobs/1/contacts', {'retry': 'yes'})
            self.assertEqual(discover.call_count, 2)

    def test_running_search_is_reused_and_missing_job_returns_404(self):
        from tests.test_admin_integration import NOW
        with self.conn:
            self.conn.execute('''INSERT INTO company_contact_searches(company_id,run_id,status,started_at)
                VALUES(1,'existing','running',?)''', (NOW.isoformat(),))
        with patch('backend.contact_discovery.discover') as discover:
            self.post('/admin/jobs/1/contacts', {})
            discover.assert_not_called()
        self.assertEqual(self.client.get('/admin/jobs/999999/contacts').status_code, 404)

    def test_superseded_run_cannot_save_contacts(self):
        def supersede(company, logger):
            with self.conn:
                self.conn.execute("UPDATE company_contact_searches SET run_id='new-run' WHERE company_id=1")
            return [CONTACT], 1
        with patch('backend.contact_discovery.discover', side_effect=supersede):
            self.post('/admin/jobs/1/contacts', {})
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_contacts').fetchone()[0], 0)
        state = self.conn.execute('SELECT run_id,status FROM company_contact_searches').fetchone()
        self.assertEqual(tuple(state), ('new-run', 'running'))
