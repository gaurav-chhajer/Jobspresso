"""Chromium checks for the admin-only Jobs Reach Out flow."""

import unittest
from unittest.mock import patch

from tests import test_contact_discovery

CONTACT = test_contact_discovery.CONTACT


class ContactDiscoveryBrowserChecks(unittest.TestCase):
    setUp = test_contact_discovery.AdminContactTests.setUp
    seed_user = test_contact_discovery.AdminContactTests.seed_user
    post = test_contact_discovery.AdminContactTests.post

    def test_contact_view_in_chromium(self):
        import os
        from pathlib import Path
        from urllib.parse import urlsplit
        from playwright.sync_api import expect, sync_playwright

        root = Path(__file__).resolve().parents[1]
        output = root / 'data/contact-discovery-browser'
        output.mkdir(exist_ok=True)
        people = [dict(CONTACT, name=name, role=role, email=email)
                  for name, role, email in [
                      ('Maya Rao', 'Co-founder and CEO', 'maya@alpha.example'),
                      ('Dev Malhotra', 'Co-founder and CTO', 'dev@alpha.example'),
                      ('Sana Iqbal', 'Talent Acquisition Lead', 'sana@alpha.example'),
                      ('Priya Sharma', 'Technical Recruiter', 'priya@alpha.example'),
                      ('Karan Shah', 'Engineering Manager', 'karan@alpha.example')]]
        for person in people:
            person['evidence'] = person['name'] + ' ' + person['role'] + ' ' + person['email']
        people[0]['evidence'] = 'Prospeo verification: VERIFIED; method: SMTP. Current employer reported by Prospeo: Alpha.'
        with patch.dict(os.environ, {'PLAYWRIGHT_BROWSERS_PATH': str(root / 'data/browser-binaries')}), sync_playwright() as runtime:
            browser = runtime.chromium.launch(headless=True)
            try:
                context = browser.new_context(service_workers='block', reduced_motion='reduce', permissions=['clipboard-read', 'clipboard-write'])
                draft_response_override = None
                def serve(route):
                    url = urlsplit(route.request.url)
                    if url.hostname != 'localhost':
                        route.abort()
                        return
                    if url.path.endswith('/reach-out/draft') and draft_response_override:
                        status, content_type, body = draft_response_override
                        route.fulfill(status=status, content_type=content_type, body=body)
                        return
                    response = self.client.open(url.path + ('?' + url.query if url.query else ''),
                        method=route.request.method, data=route.request.post_data,
                        headers={'Content-Type': route.request.headers.get('content-type', ''),
                                 'X-CSRF-Token': route.request.headers.get('x-csrf-token', '')})
                    try:
                        headers = {key: value for key, value in response.headers
                                   if key.lower() not in ('content-length', 'set-cookie')}
                        route.fulfill(status=response.status_code, headers=headers, body=response.data)
                    finally:
                        response.close()
                context.route('**/*', serve)
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto('http://localhost/jobs/1/reach-out')
                self.assertTrue(page.get_by_role('button', name='Find company contacts').is_visible())
                with patch('backend.contact_discovery.discover', return_value=(people, 1)):
                    self.post('/jobs/1/reach-out/contacts', {})
                with patch('backend.recruiter_ai.generate', return_value={'subject': 'Software Engineer enquiry', 'body': 'Hello Maya, I would like to discuss this role.'}) as generate:
                    for width in (1440, 900, 390):
                        page.set_viewport_size({'width': width, 'height': 1000})
                        for theme in ('light', 'dark'):
                            page.goto('http://localhost/jobs?job=1')
                            page.locator('#boot').wait_for(state='hidden')
                            page.evaluate('(theme) => document.documentElement.dataset.theme=theme', theme)
                            self.assertTrue(page.get_by_text('5 people found at Alpha').is_visible())
                            page.screenshot(path=str(output / f'jobs-{width}-{theme}.png'), full_page=True)
                            page.get_by_role('link', name='Find contacts and write email').click()
                            page.locator('#boot').wait_for(state='hidden')
                            page.evaluate('(theme) => document.documentElement.dataset.theme=theme', theme)
                            self.assertEqual(page.locator('#ro-people input[type=checkbox]').count(), 5)
                            self.assertEqual(page.get_by_text('Verified by Prospeo', exact=True).count(), 0)
                            self.assertEqual(page.locator('#ro-people').get_by_text('Published', exact=True).count(), 4)
                            self.assertEqual(page.get_by_role('button', name='Founders 2', exact=True).count(), 1)
                            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                            page.locator('#ro-people input[type=checkbox]').first.check()
                            page.screenshot(path=str(output / f'choose-{width}-{theme}.png'), full_page=True)
                            page.get_by_role('button', name='Write 1 email', exact=True).click()
                            expect(page.locator('#ro-body')).to_have_value('Hello Maya, I would like to discuss this role.')
                            self.assertEqual(page.locator('#ro-subject').input_value(), 'Software Engineer enquiry')
                            expect(page.locator('#ro-verification')).not_to_be_visible()
                            self.assertEqual(page.locator('#ro-purpose').input_value(), 'job_enquiry')
                            self.assertEqual(page.locator('#ro-purpose option').count(), 3)
                            page.locator('#ro-body').fill('My edited email draft.')
                            calls_before = generate.call_count
                            page.locator('#ro-purpose').select_option('referral')
                            self.assertEqual(page.locator('#ro-body').input_value(), 'My edited email draft.')
                            self.assertEqual(generate.call_count, calls_before)
                            expect(page.locator('#ro-purpose-pending')).to_be_visible()
                            page.screenshot(path=str(output / f'write-{width}-{theme}.png'), full_page=True)
                            self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                            page.get_by_role('button', name='Review emails', exact=True).click()
                            self.assertEqual(page.locator('#ro-r-body').inner_text(), 'My edited email draft.')
                            self.assertEqual(page.locator('#ro-r-source').inner_text(), 'Prospeo verification record')
                            page.locator('#ro-r-copy').click()
                            self.assertIn('My edited email draft.', page.evaluate('navigator.clipboard.readText()'))
                            page.screenshot(path=str(output / f'review-{width}-{theme}.png'), full_page=True)
                            page.get_by_role('button', name='Edit this email').click()
                            self.assertEqual(page.locator('#ro-body').input_value(), 'My edited email draft.')
                            self.assertEqual(page.locator('#ro-purpose').input_value(), 'referral')
                            page.get_by_role('button', name='Regenerate', exact=True).click()
                            expect(page.locator('#ro-body')).to_have_value('Hello Maya, I would like to discuss this role.')
                            self.assertEqual(generate.call_args.args[1]['email_purpose'], 'referral')
                            expect(page.locator('#ro-purpose-pending')).not_to_be_visible()
                            page.locator('#ro-purpose').select_option('networking')
                            page.get_by_role('button', name='Regenerate', exact=True).click()
                            expect(page.locator('#ro-purpose')).to_be_enabled()
                            self.assertEqual(generate.call_args.args[1]['email_purpose'], 'networking')
                            page.get_by_role('button', name='Back to people').click()
                            page.get_by_role('button', name='Copy email', exact=True).first.click()
                            self.assertEqual(page.evaluate('navigator.clipboard.readText()'), 'maya@alpha.example')
                            page.locator('#ro-q').fill('Priya')
                            self.assertEqual(page.locator('#ro-people input[type=checkbox]').count(), 1)
                            page.locator('#ro-q').fill('')
                            page.get_by_role('button', name='Founders 2', exact=True).click()
                            self.assertEqual(page.locator('#ro-people input[type=checkbox]').count(), 2)
                            page.get_by_role('button', name='Select group', exact=True).click()
                            self.assertEqual(page.locator('#ro-count').inner_text(), '2 selected')
                            page.get_by_role('button', name='Write 2 emails', exact=True).click()
                            self.assertEqual(page.locator('#ro-purpose').input_value(), 'networking')
                            page.get_by_role('button', name='Next person', exact=True).click()
                            expect(page.locator('#ro-purpose')).to_be_enabled()
                            self.assertEqual(page.locator('#ro-purpose').input_value(), 'job_enquiry')
                            page.get_by_role('button', name='Previous', exact=True).click()
                            self.assertEqual(page.locator('#ro-purpose').input_value(), 'networking')
                            page.get_by_role('button', name='Back to people').click()
                            page.get_by_role('button', name='Clear group', exact=True).click()
                            self.assertEqual(page.locator('#ro-count').inner_text(), '0 selected')
                    # Expire the real Flask test-client session between two people.
                    page.goto('http://localhost/jobs/1/reach-out')
                    page.locator('#ro-people input[type=checkbox]').nth(0).check()
                    page.locator('#ro-people input[type=checkbox]').nth(1).check()
                    page.get_by_role('button', name='Write 2 emails', exact=True).click()
                    expect(page.locator('#ro-body')).to_have_value('Hello Maya, I would like to discuss this role.')
                    page.locator('#ro-body').fill('Keep this first-person draft.')
                    calls_before = generate.call_count
                    with self.client.session_transaction() as session:
                        saved_session = dict(session)
                        session.pop('user_id')
                    page.get_by_role('button', name='Next person', exact=True).click()
                    expect(page.locator('#ro-draft-err')).to_contain_text('Your session expired.')
                    expect(page.get_by_role('link', name='Sign in again', exact=True)).to_be_visible()
                    self.assertNotIn('Unexpected token', page.locator('#ro-draft-err').inner_text())
                    self.assertEqual(generate.call_count, calls_before)
                    page.get_by_role('button', name='Previous', exact=True).click()
                    self.assertEqual(page.locator('#ro-body').input_value(), 'Keep this first-person draft.')
                    with self.client.session_transaction() as session:
                        session.update(saved_session)
                    page.get_by_role('button', name='Next person', exact=True).click()
                    for status, content_type, body, message in (
                        (503, 'text/html', '<html>Service unavailable</html>', 'unexpected response'),
                        (200, 'application/json', 'not JSON', 'invalid draft response'),
                        (403, 'text/plain', 'The form expired.', 'form expired or access changed')):
                        draft_response_override = (status, content_type, body)
                        page.get_by_role('button', name='Regenerate', exact=True).click()
                        expect(page.locator('#ro-draft-err')).to_contain_text(message)
                        self.assertNotIn('Unexpected token', page.locator('#ro-draft-err').inner_text())
                        expect(page.locator('#ro-sign-in')).not_to_be_visible()
                    draft_response_override = None
                    page.get_by_role('button', name='Regenerate', exact=True).click()
                    expect(page.locator('#ro-body')).to_have_value('Hello Maya, I would like to discuss this role.')
                    expect(page.locator('#ro-draft-err')).not_to_be_visible()
                    page.get_by_role('button', name='Previous', exact=True).click()
                    self.assertEqual(page.locator('#ro-body').input_value(), 'Keep this first-person draft.')
                    with self.conn:
                        self.conn.execute("UPDATE company_contacts SET role='Technical Recruiter' WHERE role LIKE '%founder%'")
                    page.goto('http://localhost/jobs/1/reach-out')
                    expect(page.get_by_role('button', name='All 5', exact=True)).to_be_visible()
                    expect(page.get_by_role('button', name='Talent acquisition 4', exact=True)).to_be_visible()
                    expect(page.get_by_role('button', name='Team members 1', exact=True)).to_be_visible()
                    self.assertEqual(page.locator('#ro-tabs button').count(), 3)
                    self.assertEqual(page.get_by_role('button', name='Founders 0', exact=True).count(), 0)
                    self.assertEqual(page.get_by_text('Verified by Prospeo', exact=True).count(), 0)
                    self.assertEqual(errors, [])
            finally:
                browser.close()
