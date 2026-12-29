import json
import unittest

from backend import role_titles
from tests.test_web_flows import WebFlowTests


class RoleFamilySettingsTests(unittest.TestCase):
    setUp = WebFlowTests.setUp
    seed_user = WebFlowTests.seed_user
    post = WebFlowTests.post

    def test_empty_family_editor_guides_next_action(self):
        self.seed_user()
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('Waiting for resume suggestions', page)
        self.assertNotIn('0 categories', page)
        self.assertNotIn('Add a category (slot', page)
        self.assertEqual(page.count('+ Add a category'), 1)
        self.assertIn('name="family_titles_6"', page)
        with self.conn:
            self.conn.execute("UPDATE users SET resume_text='' WHERE id=1")
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn('Get suggestions from your resume', page)
        self.assertNotIn('Waiting for resume suggestions', page)

    def test_company_scope_controls_subscriptions(self):
        self.seed_user()
        data = dict(name='Owner', email='owner@example.test', company_scope='any')
        self.assertEqual(self.post('/settings', data).status_code, 302)
        self.assertEqual(self.conn.execute('SELECT subscriptions_configured FROM user_settings WHERE user_id=1').fetchone()[0], 0)
        data['company_scope'] = 'selected'
        self.assertEqual(self.post('/settings', data).status_code, 302)
        self.assertEqual(self.conn.execute('SELECT subscriptions_configured FROM user_settings WHERE user_id=1').fetchone()[0], 1)
        data['company_scope'] = 'invalid'
        self.assertEqual(self.post('/settings', data).status_code, 400)
        self.assertEqual(self.conn.execute('SELECT subscriptions_configured FROM user_settings WHERE user_id=1').fetchone()[0], 1)

    def test_custom_families_save_and_control_title_gate(self):
        self.seed_user()
        data=dict(name='Owner',email='owner@example.test',family_mode='custom',
                  family_name_0='Backend Development',family_titles_0='Backend Engineer\nBackend Developer')
        self.assertEqual(self.post('/settings',data).status_code,302)
        user=self.conn.execute('SELECT * FROM users WHERE id=1').fetchone()
        profile=role_titles.current(self.conn,user)
        self.assertEqual(len(profile['families']),1)
        self.assertEqual(role_titles.match_index('Backend Developer',profile),0)
        self.assertEqual(role_titles.match_index('Backend Development',profile),0)
        self.assertIsNone(role_titles.match_index('Data Analyst',profile))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM scores WHERE is_stale=1').fetchone()[0],2)
        page=self.client.get('/settings').get_data(as_text=True)
        self.assertIn('id="families-title">Role categories</h3>', page)
        self.assertIn('aria-label="Role category 1"', page)
        self.assertIn('aria-label="Remove Backend Development"', page)
        self.assertNotIn('<summary>Backend Development', page)
        self.assertIn('Backend Development',page)
        self.assertIn('name="family_titles_0" hidden', page)
        self.assertNotIn('>Job titles<', page)
        self.assertIn('1 category</span>', page)
        self.assertIn('Switch back to automatic matching', page)
        data['family_mode']='suggested'
        self.assertEqual(self.post('/settings',data).status_code,302)
        prefs=json.loads(self.conn.execute('SELECT preferences_json FROM users WHERE id=1').fetchone()[0])
        self.assertNotIn('role_families',prefs)

    def test_name_only_custom_family_is_searchable(self):
        self.seed_user()
        data = dict(name='Owner', email='owner@example.test', family_mode='custom',
                    family_name_0='Data Analyst')
        self.assertEqual(self.post('/settings', data).status_code, 302)
        user = self.conn.execute('SELECT * FROM users WHERE id=1').fetchone()
        self.assertEqual(role_titles.match_index('Data Analyst', role_titles.current(self.conn, user)), 0)

    def test_invalid_customizations_are_rejected(self):
        self.seed_user()
        data=dict(name='Owner',email='owner@example.test',family_mode='custom')
        self.assertEqual(self.post('/settings',data).status_code,400)
        data.update(family_name_0='Software',family_titles_0='Software Engineer',
                    family_name_1='Duplicate',family_titles_1='Software Developer')
        self.assertEqual(self.post('/settings',data).status_code,400)

