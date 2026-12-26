"""Large company choices stay searchable without losing off-page subscriptions."""
import unittest

from tests import test_web_flows


class CompanySearchTests(unittest.TestCase):
    def setUp(self):
        test_web_flows.WebFlowTests.setUp(self)
        test_web_flows.WebFlowTests.seed_user(self)
        self.conn.executemany("INSERT INTO companies(name,ats_type,board_slug) VALUES(?,'ashby',?)",
                              [('Catalog company %04d'%i,'catalog-company-%d'%i) for i in range(1100)])
        self.chosen=self.conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('Zeta selected company','ashby','zeta-selected')").lastrowid
        self.conn.execute('INSERT INTO user_settings(user_id,subscriptions_configured) VALUES(1,1)')
        self.conn.execute("INSERT INTO company_subscriptions VALUES(1,?,'2026-12-03T12:00:00+00:00')",(self.chosen,))
        self.conn.commit()

    def test_search_covers_companies_beyond_initial_thousand_and_is_bounded(self):
        page=self.client.get('/settings')
        self.assertEqual(page.status_code,200)
        self.assertIn(('name="companies" value="%d" checked'%self.chosen).encode(),page.data)
        self.assertLessEqual(page.data.count(b'name="companies"'),1000)
        self.assertIn("connect-src 'self'",page.headers['Content-Security-Policy'])
        result=self.client.get('/settings/companies?q=Catalog+company+1099').json
        self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['name'],'Catalog company 1099')
        first=self.client.get('/settings/companies').json
        second=self.client.get('/settings/companies?p=2').json
        self.assertEqual(len(first['items']),12)
        self.assertEqual(len(second['items']),12)
        self.assertFalse({row['id'] for row in first['items']}&{row['id'] for row in second['items']})

    def test_saved_choices_validate_against_database_not_only_rendered_page(self):
        outside=self.conn.execute("SELECT id FROM companies WHERE name='Catalog company 1099'").fetchone()[0]
        values=test_web_flows.WebFlowTests.settings_data(self,companies=[str(self.chosen),str(outside)])
        response=test_web_flows.WebFlowTests.post(self,'/settings',values)
        self.assertEqual(response.status_code,302,response.data[:100])
        self.assertEqual({row[0] for row in self.conn.execute('SELECT company_id FROM company_subscriptions WHERE user_id=1')},{self.chosen,outside})
        values['companies']=['2147483647']
        self.assertEqual(test_web_flows.WebFlowTests.post(self,'/settings',values).status_code,400)
        self.assertEqual({row[0] for row in self.conn.execute('SELECT company_id FROM company_subscriptions WHERE user_id=1')},{self.chosen,outside})

    def test_search_has_empty_invalid_literal_and_login_states(self):
        empty=self.client.get('/settings/companies?q=NoMatchingCompany').json
        self.assertEqual(empty['items'],[])
        self.assertEqual(empty['total'],0)
        for query in ('p=0','p=bad','q='+'x'*201):
            with self.subTest(query=query):self.assertEqual(self.client.get('/settings/companies?'+query).status_code,400)
        literal=self.client.get('/settings/companies?q=%25').json
        self.assertEqual(literal['total'],0)
        self.assertEqual(self.app.test_client().get('/settings/companies').status_code,302)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM company_subscriptions').fetchone()[0],1)

    def test_non_script_search_preserves_selected_companies(self):
        page=self.client.get('/settings?company_search=Catalog+company+1099')
        self.assertEqual(page.status_code,200)
        self.assertIn(b'Catalog company 1099',page.data)
        self.assertIn(b'Zeta selected company',page.data)
        self.assertIn(b'id="company-search-controls"', page.data)
        self.assertEqual(self.conn.execute('SELECT company_id FROM company_subscriptions').fetchone()[0],self.chosen)


if __name__=='__main__':unittest.main()
