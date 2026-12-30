"""Offline integration coverage for the ZIP UI and administrative boundaries."""

import os
import re
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from backend import admin, accounts, ats_board_catalog, pipeline_skeleton as pipeline, scoring_feedback, store, tracker_analytics
from backend.app import create_app
from backend.migrate import apply_migrations
from tests import test_web_flows

NOW = datetime(2026, 11, 14, 8, tzinfo=timezone.utc)


class AdminIntegrationTests(unittest.TestCase):
    def test_mcp_token_lifecycle_and_protocol(self):
        self.assertEqual(self.client.get('/admin/area/mcp').status_code, 200)
        self.assertEqual(self.client.post('/admin/mcp/token', data={'action': 'generate'}).status_code, 403)
        protocol = self.app.test_client()
        self.assertEqual(protocol.post('/mcp', json={}).status_code, 401)
        self.assertEqual(self.client.post('/mcp', json={}).status_code, 401)

        def issue():
            issued = self.post('/admin/mcp/token', {'action': 'generate'})
            self.assertEqual(issued.status_code, 200)
            self.assertEqual(issued.headers['Cache-Control'], 'no-store')
            token = re.search(rb'value="([A-Za-z0-9_-]{43})" autocomplete="off" spellcheck="false"', issued.data)
            self.assertIsNotNone(token)
            return token.group(1).decode()

        def call(token, method='tools/list', params=None, **headers):
            return protocol.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}},
                                 headers={'Accept': 'application/json, text/event-stream',
                                          'Authorization': 'Bearer ' + token, **headers})

        token = issue()
        stored = self.conn.execute('SELECT token_hash FROM admin_mcp_tokens WHERE user_id=1').fetchone()[0]
        self.assertTrue(stored == accounts.token_digest(token))
        self.assertFalse(token.encode() in self.client.get('/admin/area/mcp').data)
        initialized = call(token, 'initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                                'clientInfo': {'name': 'test', 'version': '1'}})
        self.assertEqual(initialized.status_code, 200)
        self.assertEqual(call(token).json['result']['tools'][0]['name'], 'search_jobs')
        result = call(token, 'tools/call', {'name': 'search_jobs', 'arguments': {'query': 'Alpha'}})
        self.assertEqual(result.json['result']['structuredContent']['result'][0]['company'], 'Alpha')
        self.assertEqual(call(token, Origin='https://other.example').status_code, 403)
        self.assertEqual(protocol.post('/mcp', data=b'x' * 16385,
                                       headers={'Authorization': 'Bearer ' + token}).status_code, 413)
        replacement = issue()
        self.assertEqual(call(token).status_code, 401)
        self.assertEqual(call(replacement).status_code, 200)
        self.assertEqual(self.post('/admin/mcp/token', {'action': 'revoke'}).status_code, 302)
        self.assertEqual(call(replacement).status_code, 401)

        revoked_on_demotion = issue()
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=0, session_version=1 WHERE user_id=1')
        with self.client.session_transaction() as session:
            session['session_version'] = 1
        self.assertEqual(self.client.get('/admin/area/mcp').status_code, 403)
        self.assertEqual(self.post('/admin/mcp/token', {'action': 'generate'}).status_code, 403)
        self.assertEqual(call(revoked_on_demotion).status_code, 401)
        with self.conn:
            self.conn.execute('UPDATE accounts SET is_admin=1, session_version=2 WHERE user_id=1')
        self.assertEqual(call(revoked_on_demotion).status_code, 401)

    def test_hosted_mcp_requires_https(self):
        with patch('backend.app.hosting.application_settings',
                   return_value=('https://jobs.example.test', True, b'test-only-signing-key')):
            app = create_app(self.database)
        app.testing = True
        client = app.test_client()
        self.assertEqual(client.post('/mcp', base_url='http://jobs.example.test').status_code, 403)
        self.assertEqual(client.post('/mcp', base_url='https://jobs.example.test').status_code, 401)
        self.assertEqual(client.post('/mcp', base_url='https://other.example.test').status_code, 403)

    def test_ats_board_catalog_is_searchable_paginated_and_admin_only(self):
        self.use_test_roster('https://jobs.ashbyhq.com/catalog-%d' % index for index in range(35))
        self.conn.executemany('''INSERT INTO ats_board_catalog
            (platform,company_name,url,reported_live,reported_job_count,source_sha256,imported_at)
            VALUES('ashby',?,?,1,3,?,?)''',
            [('Catalog %03d' % i, 'https://jobs.ashbyhq.com/catalog-%d' % i, 'a' * 64, NOW.isoformat())
             for i in range(35)])
        self.conn.execute('''INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at)
            VALUES('ashby','Catalog archive','https://jobs.ashbyhq.com/catalog-archive',?,?)''', ('a' * 64, NOW.isoformat()))
        self.conn.commit()
        first = self.client.get('/admin/area/boards?q=Catalog')
        self.assertEqual(first.status_code, 200)
        self.assertIn(b'36 boards registered', first.data)
        self.assertNotIn(b'Catalog verification', first.data)
        self.assertIn(b'Catalog fetch freshness', first.data)
        self.assertIn(b'No recorded success', first.data)
        self.assertIn(b'Catalog errors by provider', first.data)
        self.assertNotIn(b'Pending: 35', first.data)
        self.assertIn(b'Fetch state', first.data)
        self.assertIn(b'Registration does not activate', first.data)
        self.assertIn(b'Catalog 000', first.data)
        self.assertNotIn(b'Catalog 034', first.data)
        second = self.client.get('/admin/area/boards?q=Catalog&p=2')
        self.assertIn(b'Catalog 034', second.data)
        self.assertNotIn(b'Catalog archive', second.data)
        self.assertNotIn(b'Catalog 000', second.data)
        self.assertNotIn(b'Catalog 000', self.client.get('/admin/area/boards?q=NoMatch').data)
        self.conn.execute('UPDATE accounts SET is_admin=0 WHERE user_id=1')
        self.conn.commit()
        self.assertEqual(self.client.get('/admin/area/boards').status_code, 403)

    def test_reenabled_user_and_company_reopen_matching_work(self):
        from backend import matching_tasks
        self.second_user()
        with self.conn:
            matching_tasks.enqueue(self.conn, 2, 'backlog', NOW)
            self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=2")
            self.conn.execute('UPDATE users SET active=0 WHERE id=2')
        admin.user_action(self.conn, 1, 2, 'enable', NOW)
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=2').fetchone()[0], 'pending')
        company = dict(self.conn.execute('SELECT * FROM companies WHERE id=1').fetchone())
        with self.conn:
            matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
            self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
            self.conn.execute('UPDATE companies SET active=0 WHERE id=1')
        self.post('/admin/companies/save',dict(company_id=1,name=company['name'],ats_type=company['ats_type'],
                  board_slug=company['board_slug'],career_source=company['career_source'] or '',active='on'))
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0], 'pending')
    seed_user = test_web_flows.WebFlowTests.seed_user
    post = test_web_flows.WebFlowTests.post

    def setUp(self):
        test_web_flows.WebFlowTests.setUp(self)
        self.seed_user()
        self.conn.execute('UPDATE accounts SET is_admin=1 WHERE user_id=1')
        self.conn.commit()
        clock=patch('backend.app.utc_now',return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def test_companies_only_display_the_roster_and_keep_other_company_records(self):
        self.conn.executemany(
            "INSERT INTO companies(name,ats_type,board_slug) VALUES(?,'ashby',?)",
            [('ScopeCo Scheduled', 'https://jobs.ashbyhq.com/astra/'),
             ('ScopeCo Linked', 'scopeco-linked'),
             ('ScopeCo YC', 'yc-employer-nectar'),
             ('ScopeCo Other', 'scopeco-other')],
        )
        linked_id = self.conn.execute("SELECT id FROM companies WHERE board_slug='scopeco-linked'").fetchone()[0]
        self.conn.execute(
            "INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at,company_id) "
            "VALUES('ashby','ScopeCo Linked','https://jobs.ashbyhq.com/bounce',?,?,?)",
            ('a' * 64, NOW.isoformat(), linked_id),
        )
        self.conn.commit()
        scheduled = self.client.get('/admin/area/companies?q=ScopeCo')
        self.assertIn(b'Showing 3 of 3 companies', scheduled.data)
        self.assertIn(b'ScopeCo Scheduled', scheduled.data)
        self.assertIn(b'ScopeCo Linked', scheduled.data)
        self.assertIn(b'ScopeCo YC', scheduled.data)
        self.assertNotIn(b'ScopeCo Other', scheduled.data)
        other = self.client.get('/admin/area/companies?scope=other&q=ScopeCo&reset=1')
        self.assertIn(b'Showing 3 of 3 companies', other.data)
        self.assertNotIn(b'ScopeCo Other', other.data)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM companies WHERE name LIKE 'ScopeCo%'").fetchone()[0], 4)
        self.assertIn(b'Showing 30 of 2000 companies', self.client.get('/admin/area/companies').data)
        with patch.object(ats_board_catalog, 'REFRESH_ROSTER', {'unregistered': 'MissingRosterCompany'}):
            missing = self.client.get('/admin/area/companies?q=MissingRosterCompany')
        self.assertIn(b'Showing 1 of 1 companies', missing.data)
        self.assertIn(b'No company record', missing.data)

    def test_roster_includes_registered_sources_regardless_of_fetch_health(self):
        for key, state, age in [('adobe', 'success', 10), ('airbnb', 'failed', 10), ('alpaca', 'success', 61)]:
            company_id = self.conn.execute(
                "INSERT INTO companies(name,ats_type,board_slug,career_source) VALUES(?,'lever',?,?)",
                ('LegacyCo ' + key, 'career-site-' + key, key),
            ).lastrowid
            stamp = (NOW - timedelta(minutes=age)).isoformat()
            self.conn.execute(
                "INSERT INTO worker_health(worker,company_id,state,updated_at,last_success_at) VALUES('fetch',?,?,?,?)",
                (company_id, state, stamp, stamp),
            )
        self.conn.commit()
        page = self.client.get('/admin/area/companies?q=LegacyCo')
        self.assertIn(b'Showing 3 of 3 companies', page.data)
        self.assertIn(b'LegacyCo adobe', page.data)
        self.assertIn(b'LegacyCo airbnb', page.data)
        self.assertIn(b'LegacyCo alpaca', page.data)

    def use_test_roster(self, sources):
        roster = patch.object(ats_board_catalog, 'REFRESH_ROSTER', {source: source for source in sources})
        roster.start()
        self.addCleanup(roster.stop)

    def test_company_filters_run_before_pagination_and_preserve_totals(self):
        self.use_test_roster('pageco-%d' % index for index in range(47))
        self.conn.executemany("INSERT INTO companies(name,ats_type,board_slug,active) VALUES(?,'lever',?,?)",
                              [('PageCo %03d' % i, 'pageco-%d' % i, int(i < 40)) for i in range(47)])
        self.conn.commit()
        first = self.client.get('/admin/area/companies?scope=other&q=PageCo')
        self.assertIn(b'Showing 30 of 47 companies', first.data)
        inactive = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=inactive')
        self.assertEqual(inactive.status_code, 200)
        self.assertEqual(inactive.data.count(b'class="co-row"'), 7)
        self.assertIn(b'Showing 7 of 7 companies', inactive.data)
        self.assertIn(b'PageCo 046', inactive.data)
        self.assertNotIn(b'PageCo 000', inactive.data)
        combined = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=inactive&health=attention')
        self.assertEqual(combined.data.count(b'class="co-row"'), 0)
        active = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=active&source=direct&health=warn&sort=name')
        self.assertIn(b'Showing 30 of 40 companies', active.data)
        self.assertIn(b'status=active', active.data)
        second = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=active&source=direct&health=warn&sort=name&p=2')
        self.assertEqual(second.data.count(b'class="co-row"'), 10)
        self.assertIn(b'PageCo 039', second.data)
        self.assertNotIn(b'PageCo 000', second.data)
        clamped = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=inactive&p=999')
        self.assertEqual(clamped.data.count(b'class="co-row"'), 7)
        for field in ('scope', 'status', 'health', 'source', 'sort'):
            self.assertEqual(self.client.get('/admin/area/companies?' + field + '=invalid').status_code, 400)

        reset = self.client.get('/admin/area/companies?scope=other&q=PageCo&status=inactive&reset=1&p=2')
        self.assertIn(b'Showing 30 of 47 companies', reset.data)
        last_id = self.conn.execute("SELECT id FROM companies WHERE name='PageCo 046'").fetchone()[0]
        self.conn.execute('INSERT INTO company_subscriptions VALUES(1,?,?)', (last_id, NOW.isoformat()))
        self.conn.execute('UPDATE jobs SET company_id=?', (last_id,))
        self.conn.commit()
        for order in ('jobs', 'subscribers'):
            response = self.client.get('/admin/area/companies?scope=other&q=PageCo&sort=' + order)
            self.assertLess(response.data.index(b'PageCo 046'), response.data.index(b'PageCo 000'))

    def test_catalog_filters_use_recent_roster_proof_and_preserve_failure_visibility(self):
        self.use_test_roster(['https://jobs.ashbyhq.com/daily-catalog'])
        board=self.conn.execute("INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at) VALUES('ashby','Daily Catalog','https://jobs.ashbyhq.com/daily-catalog',?,?)",('a'*64,NOW.isoformat())).lastrowid
        company=self.conn.execute("INSERT INTO companies(name,ats_type,board_slug,catalog_board_id) VALUES('Daily Catalog','ashby','https://jobs.ashbyhq.com/daily-catalog',?)",(board,)).lastrowid
        self.conn.execute('UPDATE ats_board_catalog SET company_id=? WHERE id=?',(company,board))
        stamp=(NOW-timedelta(minutes=30)).isoformat()
        self.conn.execute("INSERT INTO ats_board_ingestion(board_id,state,fetched_at,updated_at,last_success_at) VALUES(?,'verified',?,?,?)",(board,stamp,stamp,stamp))
        self.conn.commit()
        page=self.client.get('/admin/area/companies?scope=other&q=Daily+Catalog&health=ok')
        self.assertIn(b'Showing 1 of 1 companies',page.data)
        self.conn.execute("UPDATE ats_board_ingestion SET state='failed',error_code='network_error' WHERE board_id=?",(board,))
        self.conn.commit()
        page=self.client.get('/admin/area/companies?scope=other&q=Daily+Catalog&health=bad')
        self.assertIn(b'Showing 1 of 1 companies',page.data)
        self.conn.execute("UPDATE companies SET board_slug=? WHERE id=?",('https://jobs.ashbyhq.com/astra',company))
        self.conn.execute("UPDATE ats_board_ingestion SET state='verified',error_code='',fetched_at=? WHERE board_id=?",((NOW-timedelta(minutes=61)).isoformat(),board))
        self.conn.commit()
        self.assertIn(b'Showing 1 of 1 companies',self.client.get('/admin/area/companies?q=Daily+Catalog&health=bad').data)
        self.conn.execute("UPDATE companies SET board_slug=? WHERE id=?",('https://jobs.ashbyhq.com/daily-catalog',company))
        self.conn.execute("UPDATE ats_board_ingestion SET state='verified',error_code='',fetched_at=? WHERE board_id=?",((NOW-timedelta(hours=49)).isoformat(),board))
        self.conn.commit()
        page=self.client.get('/admin/area/companies?scope=other&q=Daily+Catalog&health=bad')
        self.assertIn(b'Showing 1 of 1 companies',page.data)

    def test_company_health_filters_cover_the_full_catalog(self):
        self.use_test_roster('healthco-%d' % index for index in range(50))
        for index in range(50):
            company_id = self.conn.execute("INSERT INTO companies(name,ats_type,board_slug,active,discovery_only,career_source) VALUES(?,'lever',?,?,?,?)",
                ('HealthCo %03d' % index, 'healthco-%d' % index, int(index != 47), int(index == 46),
                 'clutch' if index == 48 else None)).lastrowid
            if index in (45, 46, 47):
                continue
            state = 'failed' if index in (40, 49) else 'running' if index in (42, 43) else 'idle' if index == 44 else 'success'
            updated = NOW - timedelta(hours=2) if index == 41 else NOW - timedelta(minutes=16) if index == 43 else NOW
            error = 'source_error' if index == 40 else 'coverage_incomplete' if index == 49 else ''
            self.conn.execute('INSERT INTO worker_health(worker,company_id,state,updated_at,error_code) VALUES(\'fetch\',?,?,?,?)',
                              (company_id, state, updated.isoformat(), error))
        self.conn.commit()
        for health, count in (('bad', 4), ('warn', 2), ('run', 1), ('ok', 41), ('off', 2), ('attention', 6)):
            response = self.client.get('/admin/area/companies?scope=other&q=HealthCo&health=' + health)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data.count(b'class="co-row"'), min(30, count))
            self.assertIn(('Showing %d of %d companies' % (min(30, count), count)).encode(), response.data)
        response = self.client.get('/admin/area/companies?scope=other&q=HealthCo&status=inactive&health=off&source=direct')
        self.assertEqual(response.data.count(b'class="co-row"'), 1)
        self.assertIn(b'HealthCo 047', response.data)

    def test_company_counts_cover_all_search_results_on_every_page(self):
        self.use_test_roster('countco-%d' % index for index in range(65))
        self.conn.executemany("INSERT INTO companies(name,ats_type,board_slug,active,discovery_only) VALUES(?,'lever',?,?,?)",
                              [('CountCo %03d' % i, 'countco-%d' % i, int(i % 2 == 0), int(i % 3 == 0))
                               for i in range(65)])
        self.conn.commit()
        for page in (1, 2, 3):
            response = self.client.get('/admin/area/companies?scope=other&q=CountCo&p=' + str(page))
            self.assertEqual(response.status_code, 200)
            for key, count in (('all', 65), ('attention', 22), ('active', 33), ('inactive', 32), ('discovery', 22)):
                self.assertRegex(response.data, ('data-filter="%s"[^>]*>[^<]*<b>%d</b>' % (key, count)).encode())
        empty = self.client.get('/admin/area/companies?scope=other&q=NoSuchCompany')
        self.assertIn(b'data-total="0"', empty.data)

    def test_discovery_companies_are_not_failed_direct_feeds_or_checkable_boards(self):
        self.use_test_roster(['https://www.ycombinator.com/companies/example/jobs'])
        company_id = self.conn.execute("INSERT INTO companies(name,ats_type,board_slug,active,discovery_only) VALUES('DiscoverySourceOnly','greenhouse','yc-employer-example',1,1)").lastrowid
        self.conn.commit()
        response = self.client.get('/admin/area/companies?scope=other&q=DiscoverySourceOnly')
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.data, b'data-filter="attention"[^>]*>[^<]*<b>0</b>')
        self.assertIn(b'data-attention="0"', response.data)
        self.assertIn(b'No scheduled direct feed.', response.data)
        self.assertNotIn(b'No fetch report yet', response.data)
        with patch.object(pipeline, 'fetch_jobs_for_company') as fetch:
            self.assertEqual(self.post('/admin/companies/' + str(company_id) + '/check', dict(confirm_check='yes')).status_code, 400)
        fetch.assert_not_called()

    def second_user(self, admin_role=0):
        self.conn.execute("INSERT INTO users(id,name,email,resume_text) VALUES(2,'Student','admin-prefix@example.test','Private second resume')")
        self.conn.execute("INSERT INTO accounts(user_id,password_hash,is_admin,created_at) VALUES(2,'test-only',?,'2026-10-01T00:00:00+00:00')",(admin_role,))
        self.conn.commit()

    def test_all_eleven_pages_render_real_data(self):
        for page,_ in admin.PAGES:
            with self.subTest(page=page), self.client.get('/admin/area/'+page) as response:
                self.assertEqual(response.status_code,200)
                self.assertNotIn(b'Python resume',response.data)
                self.assertNotIn(b'Kaveri Pay',response.data)
                self.assertIn(b'Audit log',response.data)

    def test_queue_explains_inactive_stale_scores_without_resume_text(self):
        self.conn.execute('UPDATE scores SET is_stale=1')
        self.conn.execute('UPDATE jobs SET is_active=0 WHERE id=1')
        self.conn.commit()
        with self.client.get('/admin/area/queue') as response:
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'Stale score reasons', response.data)
            self.assertIn(b'Job inactive', response.data)
            self.assertNotIn(b'Python resume', response.data)

    def test_student_email_prefix_never_grants_admin(self):
        self.second_user()
        with self.client.session_transaction() as session:
            session['user_id']=2
        for page,_ in admin.PAGES:
            with self.client.get('/admin/area/'+page) as response:
                self.assertEqual(response.status_code,403)
                self.assertIn(b'Admins only',response.data)
        with self.client.get('/settings') as response:
            self.assertNotIn(b'>Admin</a>',response.data)
        response=self.post('/admin/users/1/action',dict(action='disable'))
        self.assertEqual(response.status_code,403)
        self.assertEqual(self.conn.execute('SELECT active FROM users WHERE id=1').fetchone()[0],1)

    def test_actions_require_csrf(self):
        response=self.client.post('/admin/users/1/action',data={'action':'signout'})
        self.assertEqual(response.status_code,403)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM admin_audit_log').fetchone()[0],0)

    def test_user_actions_invalidate_sessions_and_audit(self):
        self.second_user()
        for action in ('disable','enable','promote','demote','signout','unlock'):
            response=self.post('/admin/users/2/action',dict(action=action))
            self.assertEqual(response.status_code,302)
        row=self.conn.execute('SELECT session_version,is_admin FROM accounts WHERE user_id=2').fetchone()
        self.assertEqual(tuple(row),(5,0))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM admin_audit_log').fetchone()[0],6)
        self.assertEqual(self.conn.execute('SELECT revision FROM matching_tasks WHERE user_id=2').fetchone()[0],3)

    def test_last_usable_admin_protected(self):
        self.second_user(admin_role=1)
        self.conn.execute('UPDATE users SET active=0 WHERE id=2')
        self.conn.commit()
        for action in ('disable','demote'):
            with self.assertRaises(ValueError):
                admin.user_action(self.conn,2,1,action,NOW)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM admin_audit_log').fetchone()[0],0)

    def test_invalid_actions_leave_data_unchanged(self):
        self.assertEqual(self.post('/admin/jobs/1/action',dict(action='drop')).status_code,400)
        self.assertEqual(self.post('/admin/queue/action',dict(action='drop')).status_code,400)
        self.assertEqual(self.post('/admin/companies/1/check',{}).status_code,400)
        self.assertEqual(self.post('/admin/users/1/email',dict(action='reset')).status_code,400)

    def test_manual_job_closure_survives_ingestion(self):
        self.post('/admin/jobs/1/action',dict(action='close'))
        pipeline.upsert_jobs(self.conn,1,[dict(external_id='1',title='Updated role',raw_json={'content':'Python job'},url='https://example.test/apply')])
        self.assertEqual(tuple(self.conn.execute('SELECT is_active,admin_closed FROM jobs WHERE id=1').fetchone()),(0,1))
        self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
        self.conn.commit()
        self.post('/admin/jobs/1/action',dict(action='reopen'))
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=1').fetchone()[0],1)
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0],'pending')

    def test_board_check_is_read_only_and_failure_is_audited(self):
        before=self.conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        with patch.object(pipeline,'fetch_jobs_for_company',return_value=[{}]):
            self.assertEqual(self.post('/admin/companies/1/check',dict(confirm_check='yes')).status_code,302)
        with patch.object(pipeline,'fetch_jobs_for_company',side_effect=ValueError('private response')):
            self.post('/admin/companies/1/check',dict(confirm_check='yes'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],before)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM admin_audit_log').fetchone()[0],4)
        self.assertNotIn('private response',str(self.conn.execute('SELECT detail FROM admin_audit_log').fetchall()))

    def test_only_my_companies_filter_is_user_scoped(self):
        self.conn.execute("INSERT INTO company_subscriptions VALUES(1,1,?)",(NOW.isoformat(),))
        self.conn.commit()
        rows,_=store.matches(self.conn,1,store.filters({'only_mine':'1'}),NOW)
        self.assertEqual([row['job_id'] for row in rows],[1])
        self.assertEqual(self.client.get('/jobs?only_mine=1&job=2').status_code,404)
        self.assertEqual(self.client.get('/jobs?only_mine=2').status_code,400)

    def test_queue_requeues_failed_not_running(self):
        self.second_user()
        with self.conn:
            self.conn.execute("INSERT INTO matching_tasks(user_id,reason,status,updated_at) VALUES(1,'resume','failed',?)",(NOW.isoformat(),))
            self.conn.execute("INSERT INTO matching_tasks(user_id,reason,status,updated_at) VALUES(2,'resume','running',?)",(NOW.isoformat(),))
        self.post('/admin/queue/action',dict(action='failed'))
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0],'pending')
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=2').fetchone()[0],'running')

    def application(self, days, status='applied'):
        with self.conn:
            store.save_application(self.conn,1,dict(title='Role',company_name='Alpha',status=status),NOW-timedelta(days=days))
        return self.conn.execute('SELECT MAX(id) FROM applications').fetchone()[0]

    def transition(self, aid, status, days=0):
        with self.conn:
            store.save_application(self.conn,1,dict(application_id=str(aid),status=status),NOW-timedelta(days=days))

    def test_response_age_boundary_small_sample_and_saved_exclusion(self):
        self.application(14)
        self.application(3)
        self.application(30,'saved')
        aid=self.application(3)
        self.transition(aid,'rejected',1)
        o=tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']
        self.assertEqual((o['eligible'],o['responses'],o['interviews'],o['median_days']),(2,1,0,2.0))
        with self.client.get('/analytics') as response:
            self.assertEqual(response.status_code,200)
            self.assertIn(b'1 of 2 replied',response.data)

    def test_interview_history_survives_later_rejection_and_notes_do_not_add_events(self):
        aid=self.application(20)
        self.transition(aid,'screen',15)
        self.transition(aid,'assessment',12)
        self.transition(aid,'interview',10)
        self.transition(aid,'rejected',2)
        self.transition(aid,'rejected',1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM application_events WHERE application_id=?',(aid,)).fetchone()[0],5)
        o=tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']
        self.assertEqual((o['responses'],o['interviews'],o['median_days']),(1,1,5.0))

    def test_no_reply_and_empty_outcomes(self):
        self.assertIsNone(tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']['response_rate'])
        self.application(20,'no_reply')
        o=tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']
        self.assertEqual((o['eligible'],o['responses'],o['median_days']),(1,0,None))

    def test_legacy_reply_dates_excluded_from_median(self):
        aid=self.application(20,'interview')
        with self.conn:
            self.conn.execute('UPDATE application_events SET date_known=0 WHERE application_id=?',(aid,))
        self.transition(aid,'offer')
        o=tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']
        self.assertEqual(o['responses'],1)
        self.assertIsNone(o['median_days'])

    def test_ist_first_strong_once_despite_rescore_and_closure(self):
        # Sunday 18:30 UTC is Monday midnight in IST.
        first='2026-11-08T18:30:00+00:00'
        with self.conn:
            self.conn.execute('DELETE FROM strong_match_firsts')
            self.conn.execute('UPDATE scores SET fit_score=80,scored_at=? WHERE job_id=2',(first,))
            self.conn.execute("UPDATE scores SET fit_score=50,scored_at='2026-11-10T00:00:00+00:00' WHERE job_id=2")
            self.conn.execute("UPDATE scores SET fit_score=95,scored_at='2026-11-12T00:00:00+00:00' WHERE job_id=2")
            self.conn.execute('UPDATE jobs SET is_active=0 WHERE id=2')
            store.save_application(self.conn,1,dict(job_id='2',status='applied'),NOW)
        result=tracker_analytics.snapshot(self.conn,1,NOW)
        self.assertEqual((result['strong_weeks'][-1]['week'],result['strong_weeks'][-1]['count'],result['strong_weeks'][-1]['applied']),('2026-11-09',1,1))
        self.assertEqual(self.conn.execute('SELECT match_first_at FROM strong_match_firsts WHERE job_id=2').fetchone()[0],first)

    def test_admin_pagination_preserves_search(self):
        for uid in range(2,34):
            self.conn.execute('INSERT INTO users(id,name,email,resume_text) VALUES(?,?,?,?)',(uid,'Synthetic',f'synthetic{uid}@example.test',''))
            self.conn.execute('INSERT INTO accounts(user_id,password_hash,created_at) VALUES(?,?,?)',(uid,'test-only',NOW.isoformat()))
        self.conn.commit()
        response=self.client.get('/admin/area/users?q=Synthetic')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'p=2',response.data)

    def test_migration_preserves_applications_and_followups_with_foreign_keys(self):
        conn=sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('PRAGMA foreign_keys=ON')
        conn.executescript(pipeline.SCHEMA)
        paths=list((Path(admin.__file__).parent/'migrations').glob('*.sql'))
        with patch('backend.migrate.Path.glob',return_value=[p for p in paths if p.name<'033']):
            apply_migrations(conn)
        with conn:
            conn.execute("INSERT INTO users(id,email,resume_text) VALUES(1,'synthetic@example.test','')")
            conn.execute("INSERT INTO applications(id,user_id,title,company_name,status,created_at,updated_at) VALUES(7,1,'Role','Alpha','interview',?,?)",(NOW.isoformat(),NOW.isoformat()))
            conn.execute("INSERT INTO recruiter_followups VALUES(7,1,'2026-11-15',?)",(NOW.isoformat(),))
        apply_migrations(conn)
        self.assertEqual(conn.execute('SELECT id,status FROM applications').fetchone(),(7,'interview'))
        self.assertEqual(conn.execute('SELECT application_id FROM recruiter_followups').fetchone()[0],7)
        self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(conn.execute('SELECT date_known FROM application_events').fetchone()[0],0)
        apply_migrations(conn)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM application_events').fetchone()[0],1)

    def test_repeated_score_upserts_keep_first_strong(self):
        first=self.conn.execute('SELECT match_first_at FROM strong_match_firsts WHERE job_id=1').fetchone()[0]
        pipeline.store_score(self.conn,1,1,dict(fit_score=95,reasoning='Updated'))
        pipeline.store_score(self.conn,1,1,dict(fit_score=20,reasoning='Updated'))
        pipeline.store_score(self.conn,1,1,dict(fit_score=80,reasoning='Updated'))
        self.assertEqual(self.conn.execute('SELECT match_first_at FROM strong_match_firsts WHERE job_id=1').fetchone()[0],first)

    def test_deletion_requires_email_and_preserves_audit_without_personal_data(self):
        self.second_user()
        self.post('/admin/users/2/delete',dict(confirm_email='wrong@example.test'))
        self.assertIsNotNone(self.conn.execute('SELECT 1 FROM users WHERE id=2').fetchone())
        self.post('/admin/users/2/delete',dict(confirm_email='admin-prefix@example.test'))
        self.assertIsNone(self.conn.execute('SELECT 1 FROM users WHERE id=2').fetchone())
        row=self.conn.execute("SELECT actor_id,target_id,detail FROM admin_audit_log WHERE action='delete_user'").fetchone()
        self.assertEqual((row[0],row[1]),(1,2))
        self.assertNotIn('@',row[2])

    def test_company_validation_prevents_urls_and_known_unavailable_activation(self):
        original=self.conn.execute('SELECT COUNT(*) FROM companies').fetchone()[0]
        for slug,source in [('https://evil.example/path',''),('career-site-clutch','clutch')]:
            self.post('/admin/companies/save',dict(name='New',ats_type='lever',board_slug=slug,career_source=source,active='on'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM companies').fetchone()[0],original)
        self.post('/admin/companies/save',dict(name='New',ats_type='lever',board_slug='synthetic-new',active='on'))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM companies').fetchone()[0],original+1)
        for source in ('icici', 'futuresfirst'):
            self.post('/admin/companies/save',dict(name=source,ats_type='lever',
                board_slug='career-site-'+source,career_source=source,active='on'))
            self.assertEqual(self.conn.execute('SELECT active FROM companies WHERE career_source=?', (source,)).fetchone()[0],1)

    def test_verification_email_and_single_use_redemption(self):
        self.second_user()
        with self.conn:
            self.conn.execute('UPDATE accounts SET email_verified=0 WHERE user_id=2')
        with patch.object(pipeline,'validate_email_configuration'), patch.object(pipeline,'deliver_account_email') as delivery:
            self.post('/admin/users/2/email',dict(action='verify',confirm_send='yes'))
            self.assertEqual(delivery.call_count,1)
            code=delivery.call_args.args[2].split('\n\n')[-1]
            self.post('/admin/users/2/email',dict(action='verify',confirm_send='yes'))
            self.assertEqual(delivery.call_count,1)
        visitor=self.app.test_client()
        visitor.get('/verify-account').close()
        with visitor.session_transaction() as session:
            csrf=session['csrf']
        for expected in (302,400):
            with visitor.post('/verify-account',data=dict(email='admin-prefix@example.test',code=code,csrf_token=csrf)) as response:
                self.assertEqual(response.status_code,expected)
        self.assertEqual(self.conn.execute('SELECT email_verified FROM accounts WHERE user_id=2').fetchone()[0],1)
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=2').fetchone()[0], 'pending')

    def test_reset_email_mocked_and_failure_does_not_report_success(self):
        self.second_user()
        with patch.object(pipeline,'validate_email_configuration'), patch.object(pipeline,'deliver_account_email',side_effect=RuntimeError('private provider detail')) as delivery:
            self.post('/admin/users/2/email',dict(action='reset',confirm_send='yes'))
            self.assertEqual(delivery.call_count,1)
        row=self.conn.execute('SELECT detail FROM admin_audit_log ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertIn('unconfirmed',row)
        self.assertNotIn('private provider',row)

    def test_invitations_pending_send_guard_revoke_and_resend(self):
        with patch.object(pipeline,'validate_email_configuration'), patch.object(pipeline,'deliver_account_email') as delivery:
            form=dict(action='send',email='new@example.test',confirm_send='yes')
            self.post('/admin/invites/action',form)
            self.post('/admin/invites/action',form)
            self.assertEqual(delivery.call_count,1)
            iid=self.conn.execute("SELECT rowid FROM account_tokens WHERE purpose='invite'").fetchone()[0]
            self.post('/admin/invites/action',dict(action='revoke',invitation_id=str(iid)))
            self.post('/admin/invites/action',dict(form,action='resend'))
            self.assertEqual(delivery.call_count,2)

    def test_score_rating_snapshots_actual_score_for_quality_band(self):
        row=self.conn.execute('SELECT id,fit_score,reasoning,matched_skills,missing_requirements,evaluation_json,deterministic_json,scored_at FROM scores WHERE job_id=1').fetchone()
        self.post('/jobs/score-feedback',dict(job_id='1',score_signature=scoring_feedback.score_signature(row),rating='-1'))
        self.assertEqual(self.conn.execute('SELECT fit_score FROM score_feedback').fetchone()[0],85)
        response=self.client.get('/admin/area/quality')
        self.assertIn(b'Strong (80+)',response.data)

    def test_score_quality_surfaces_saved_review_clauses_and_failed_tasks(self):
        self.conn.execute("""UPDATE scores SET is_stale=0, deterministic_json=?
                            WHERE job_id=1""",
                          ('{"requirement_coverage":{"needs_review":["Python programming"]}}',))
        self.conn.execute("""INSERT INTO matching_tasks(user_id,reason,status,last_error,updated_at)
                            SELECT user_id,'backlog','failed','scoring_failed','2026-12-01T00:00:00Z'
                            FROM scores WHERE job_id=1 LIMIT 1""")
        self.conn.commit()
        response = self.client.get('/admin/area/quality')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Python programming', response.data)
        self.assertIn(b'Check resume evidence for', response.data)
        self.assertIn(b'Inspect the scoring worker error', response.data)

    def test_score_review_rejects_invented_evidence_and_preserves_saved_score(self):
        row = self.conn.execute('SELECT id,user_id,fit_score FROM scores WHERE job_id=1').fetchone()
        self.conn.execute('UPDATE scores SET is_stale=0 WHERE id=?', (row['id'],))
        self.conn.execute("UPDATE users SET resume_text='Built Python services' WHERE id=?", (row['user_id'],))
        self.conn.commit()
        with patch.object(pipeline, 'GROQ_API_KEY', 'synthetic'), \
                patch.object(pipeline, 'extract_job_description', return_value='Python required'), \
                patch('backend.llm_gateway._openai_compatible') as provider:
            provider.return_value = ('{"verdict":"supported","requirement":"Python required",'
                                     '"evidence":"Built Python services","rationale":"Relevant experience"}', 10, 10)
            response = self.post('/admin/quality/review', {'score_id': str(row['id'])})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['review']['verdict'], 'supported')
            provider.return_value = ('{"verdict":"supported","requirement":"Python required",'
                                     '"evidence":"Ten years of Python","rationale":"Relevant experience"}', 10, 10)
            response = self.post('/admin/quality/review', {'score_id': str(row['id'])})
            self.assertEqual(response.status_code, 502)
        self.assertEqual(self.conn.execute('SELECT fit_score FROM scores WHERE id=?',
                                           (row['id'],)).fetchone()[0], row['fit_score'])

    def test_resume_improvement_is_admin_only_and_uses_only_groq_slots_three_to_seven(self):
        from backend import resume_improvement
        self.assertIn(b'Draft resume for this job', self.client.get('/jobs?job=1').data)
        fake = Mock()
        fake.status_code = 200
        fake.json.return_value = {'choices': [{'message': {'content': 'Python resume\nTailored draft'}}]}
        environment = {f'GROQ_API_KEY_{slot}': '' for slot in range(3, 8)}
        environment['GROQ_API_KEY_4'] = 'synthetic-slot-four'
        with patch.dict(os.environ, environment), patch.object(resume_improvement.requests, 'post', return_value=fake) as send:
            response = self.post('/jobs/1/improve-resume', {})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Tailored draft', response.data)
        self.assertIn(b'not changed your saved resume', response.data)
        self.assertEqual(self.conn.execute('SELECT resume_text FROM users WHERE id=1').fetchone()[0], 'Python resume')
        self.assertEqual(send.call_args.kwargs['headers']['Authorization'], 'Bearer synthetic-slot-four')
        self.assertIn('Software Engineer 1', send.call_args.kwargs['json']['messages'][1]['content'])
        self.assertTrue(fake.close.called)

    def test_non_admin_cannot_generate_resume_improvement(self):
        self.second_user()
        with self.client.session_transaction() as session:
            session['user_id'], session['session_version'] = 2, 0
        from backend import resume_improvement
        with patch.object(resume_improvement.requests, 'post') as send:
            response = self.post('/jobs/1/improve-resume', {})
        self.assertEqual(response.status_code, 403)
        send.assert_not_called()

    def test_duplicates_close_older_open_copy_and_audit(self):
        with self.conn:
            self.conn.execute("UPDATE companies SET name='Alpha' WHERE id=2")
            self.conn.execute("UPDATE jobs SET title='Same role' WHERE id IN (1,2)")
            self.conn.execute("UPDATE jobs SET first_seen_at='2026-11-12T00:00:00+00:00' WHERE id=2")
        self.assertEqual(self.client.get('/admin/area/jobs?tab=duplicates').status_code,200)
        self.assertEqual(self.post('/admin/jobs/1/deduplicate',dict(confirm_close='yes')).status_code,302)
        self.assertEqual([row[0] for row in self.conn.execute('SELECT id FROM jobs WHERE is_active=1')],[2])
        self.assertEqual(self.conn.execute("SELECT target_id FROM admin_audit_log WHERE action='close_duplicate'").fetchone()[0],1)

    def test_response_percentages_and_even_median(self):
        ids=[self.application(20) for _ in range(5)]
        self.transition(ids[0],'assessment',18)
        self.transition(ids[1],'offer',16)
        o=tracker_analytics.snapshot(self.conn,1,NOW)['outcomes']
        self.assertEqual((o['response_rate'],o['interview_rate'],o['median_days']),(40.0,20.0,3.0))
        response=self.client.get('/analytics')
        self.assertIn(b'40.0%',response.data)
        self.assertIn(b'20.0%',response.data)


if __name__=='__main__':
    unittest.main()
