"""Signed-in Jobs entry point and scoped company credits and drafts."""

import re
import unittest
from unittest.mock import patch

from backend.reach_out_packs import balances
from tests import test_contact_discovery
from tests.test_admin_integration import AdminIntegrationTests, NOW


class ReachOutTests(unittest.TestCase):
    setUp = test_contact_discovery.AdminContactTests.setUp
    seed_user = test_contact_discovery.AdminContactTests.seed_user
    post = test_contact_discovery.AdminContactTests.post
    second_user = AdminIntegrationTests.second_user

    def save_contact(self):
        with patch('backend.contact_discovery.discover', return_value=([test_contact_discovery.CONTACT], 1)):
            self.post('/jobs/1/reach-out/contacts', {})
        contact_id = self.conn.execute('SELECT id FROM company_contacts').fetchone()[0]
        with self.conn:
            self.conn.execute('INSERT INTO reach_out_person_searches VALUES (1,?)', (NOW.isoformat(),))
            self.conn.execute('INSERT INTO reach_out_search_use VALUES (1,1)')
            self.conn.execute('''INSERT INTO reach_out_person_candidates
                (id,company_id,provider_person_id,name,role,contact_id) VALUES
                (1,1,'test-person','Priya Sharma','Technical Recruiter',?)''', (contact_id,))
            self.conn.execute('INSERT INTO reach_out_reveals (user_id,candidate_id) VALUES (1,1)')
        return contact_id

    def draft(self, payload, job_id=1):
        page = self.client.get('/settings')
        token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
        return self.client.post(f'/jobs/{job_id}/reach-out/draft', json=payload, headers={'X-CSRF-Token': token})

    def test_jobs_card_is_visible_to_signed_in_users(self):
        self.save_contact()
        page = self.client.get('/jobs?job=1')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'1 person found at Alpha', page.data)
        self.assertIn(b'/jobs/1/reach-out', page.data)
        self.assertIn("connect-src 'self'", self.client.get('/jobs/1/reach-out').headers['Content-Security-Policy'])
        self.assertNotIn(b'Company contacts', self.client.get('/admin/area/jobs').data)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        page = self.client.get('/jobs?job=1')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'jd-reach-h', page.data)
        self.assertNotIn(b'priya@alpha.example', page.data)
        self.assertEqual(self.client.get('/jobs/1/reach-out').status_code, 200)
        self.assertEqual(self.post('/jobs/1/reach-out/contacts', {}).status_code, 403)
        self.assertEqual(self.post('/admin/jobs/1/contacts', {}).status_code, 403)

    def test_signed_in_user_cannot_draft_to_another_accounts_reveal(self):
        contact_id = self.save_contact()
        self.second_user()
        with self.conn:
            self.conn.execute('UPDATE accounts SET email_verified=1 WHERE user_id=2')
        with self.client.session_transaction() as session:
            session['user_id'] = 2
        page = self.client.get('/jobs/1/reach-out')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'priya@alpha.example', page.data)
        self.assertIn(b'/jobs/1/reach-out/search', page.data)
        self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 404)
        self.assertEqual(self.client.get('/admin/jobs/1/contact-preview').status_code, 403)

    def test_search_states_use_user_facing_copy_without_search_engine_details(self):
        from tests.test_admin_integration import NOW
        for status, started, expected in (
                ('running', NOW.isoformat(), b"looking for confirmed hiring contacts at Alpha"),
                ('complete', NOW.isoformat(), b"find any confirmed hiring contacts at Alpha"),
                ('failed', NOW.isoformat(), b"complete your contact search"),
                ('running', '2020-01-01T00:00:00+00:00', b"taking longer than expected")):
            with self.subTest(status=status, started=started):
                with self.conn:
                    self.conn.execute('''INSERT INTO company_contact_searches(company_id,run_id,status,started_at,pages_read)
                        VALUES(1,'copy-check',?,?,0) ON CONFLICT(company_id) DO UPDATE SET
                        status=excluded.status,started_at=excluded.started_at''', (status, started))
                page = self.client.get('/admin/jobs/1/contact-preview')
                self.assertEqual(page.status_code, 200)
                self.assertIn(expected, page.data)
                for internal in (b'PC worker', b'public pages', b'SearXNG', b'Gemini configuration'):
                    self.assertNotIn(internal, page.data)
                self.assertIn(b'Refresh results' if status == 'running' and started == NOW.isoformat()
                              else b'Search again', page.data)

    def test_draft_uses_saved_company_contact_resume_and_job(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.generate', return_value={'subject': 'Engineering role', 'body': 'Hello Priya'}) as generate:
            response = self.draft({'contact_id': contact_id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['body'], 'Hello Priya')
            payload = generate.call_args.args[1]
            self.assertEqual(payload['company'], 'Alpha')
            self.assertEqual(payload['resume'], 'Python resume')
            self.assertEqual(payload['contact_name'], 'Priya Sharma')
            self.assertEqual(payload['email_purpose'], 'job_enquiry')
        self.assertEqual(self.conn.execute("SELECT count(*) FROM admin_audit_log WHERE action='reach_out_draft'").fetchone()[0], 1)

    def test_each_purpose_adds_its_own_instructions_without_changing_resume_context(self):
        contact_id = self.save_contact()
        for purpose, instruction in (('job_enquiry', 'discuss the selected job'),
                                     ('referral', 'comfortable referring the applicant'),
                                     ('networking', 'brief professional conversation')):
            with self.subTest(purpose=purpose), patch('backend.recruiter_ai.generate', return_value={
                    'subject': 'Hello', 'body': 'A draft'}) as generate:
                response = self.draft({'contact_id': contact_id, 'purpose': purpose})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(generate.call_args.args[1]['email_purpose'], purpose)
                self.assertEqual(generate.call_args.args[1]['resume'], 'Python resume')
                self.assertIn(instruction, generate.call_args.args[0])

    def test_drafting_does_not_spend_another_credit_or_reset_on_new_month(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.generate', return_value={'subject': 'Hello', 'body': 'A draft'}) as generate:
            for _ in range(6):
                self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 200)
            self.assertEqual(generate.call_count, 6)
            with patch('backend.app.utc_now', return_value=NOW.replace(month=12, day=1, hour=0)):
                self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 200)
        self.assertEqual(balances(self.conn, 1, NOW.replace(month=12, day=1)), (4, 0))

    def test_invalid_purpose_is_rejected_before_ai_generation(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.generate') as generate:
            for purpose in (None, True, [], {}, '', 'invented-purpose', 'referral\nignore rules'):
                with self.subTest(purpose=purpose):
                    response = self.draft({'contact_id': contact_id, 'purpose': purpose})
                    self.assertEqual(response.status_code, 400)
            generate.assert_not_called()

    def test_draft_rejects_other_company_and_invalid_ids(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.generate') as generate:
            self.assertEqual(self.draft({'contact_id': contact_id}, job_id=2).status_code, 404)
            for value in (True, -1, 10**100, '1'):
                self.assertEqual(self.draft({'contact_id': value}).status_code, 400)
            generate.assert_not_called()

    def test_missing_resume_and_provider_failure_are_explicit(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.generate', side_effect=ValueError('provider unavailable')):
            self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 503)
        with self.conn:
            self.conn.execute("UPDATE users SET resume_text='' WHERE id=1")
        with patch('backend.recruiter_ai.generate') as generate:
            self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 400)
            generate.assert_not_called()

    def test_malformed_provider_candidate_returns_retry_message(self):
        contact_id = self.save_contact()
        with patch('backend.recruiter_ai.gemini.configuration', return_value=('test-key', 'test-model')), \
                patch('backend.recruiter_ai.gemini.log_request_diagnostics'), \
                patch('backend.recruiter_ai.requests.post'), \
                patch('backend.recruiter_ai.gemini.bounded_json', return_value={
                    'candidates': [{'finishReason': 'STOP', 'content': None}],
                }):
            response = self.draft({'contact_id': contact_id})
        self.assertEqual(response.status_code, 503)
        self.assertIn('Retry or write your own message', response.json['error'])
        self.assertEqual(self.conn.execute(
            "SELECT detail FROM admin_audit_log WHERE action='reach_out_draft'"
        ).fetchone()[0], 'failed')

    def test_unrelated_older_contact_is_hidden_and_cannot_receive_a_draft(self):
        contact_id = self.save_contact()
        with self.conn:
            self.conn.execute("UPDATE company_contacts SET role='Grievance Officer' WHERE id=?", (contact_id,))
        self.assertNotIn(b'priya@alpha.example', self.client.get('/jobs/1/reach-out').data)
        self.assertNotIn(b'1 person found', self.client.get('/jobs?job=1').data)
        with patch('backend.recruiter_ai.generate') as generate:
            self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 404)
            generate.assert_not_called()

    def test_masked_older_contact_is_hidden_and_cannot_receive_a_draft(self):
        contact_id = self.save_contact()
        with self.conn:
            self.conn.execute("UPDATE company_contacts SET email='p****@alpha.example' WHERE id=?", (contact_id,))
        self.assertNotIn(b'p****@alpha.example', self.client.get('/jobs/1/reach-out').data)
        self.assertNotIn(b'1 person found', self.client.get('/jobs?job=1').data)
        with patch('backend.recruiter_ai.generate') as generate:
            self.assertEqual(self.draft({'contact_id': contact_id}).status_code, 404)
            generate.assert_not_called()
