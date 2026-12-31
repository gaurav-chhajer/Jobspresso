"""Sync identity, additive preservation and authoritative profile boundaries."""

import json
import sqlite3
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from scripts import sync_hosted
from tests.test_cloud_worker import CloudEndpointTests, NOW


class ObservationEndpointTests(CloudEndpointTests):
    def test_yc_catalog_and_observations_keep_employers_and_queue_work(self):
        from tests.test_yc_career_source import YCTests, posting
        self.assertEqual(self.call('sync-catalog', {'sources': ['yc']}).status_code, 200)
        source = next(row for row in self.call('companies').json['companies'] if row['career_source'] == 'yc')
        jobs = YCTests().fetch([posting(101, 'Startup Alpha', 'startup-alpha'),
                               posting(102, 'Startup Beta', 'startup-beta')])
        payload = dict(company_id=source['id'], fingerprint=source['fingerprint'], mode='observed', jobs=jobs)
        for _ in range(2):
            self.assertEqual(self.call('observations', payload).status_code, 200)
        rows = self.conn.execute("SELECT c.name,j.external_id FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.external_id LIKE 'yc-%' ORDER BY j.external_id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [('Startup Alpha', 'yc-101'), ('Startup Beta', 'yc-102')])
        self.assertFalse(any(row['board_slug'].startswith('yc-employer-') for row in self.call('companies').json['companies']))
        work = self.call('work?company_id=' + str(source['id'])).json['items']
        self.assertEqual({item['company_name'] for item in work}, {'Startup Alpha', 'Startup Beta'})
        item = work[0]
        data = dict(user_id=1, job_id=item['job']['id'], fingerprint=item['fingerprint'],
                    description='<p>Python and SQL services.</p>', title=item['job']['title'], location='Remote')
        response = self.call('description', data)
        self.assertEqual(response.status_code, 200)
        data['fingerprint'] = response.json['fingerprint']
        job_id = item['job']['id']
        raw = json.loads(self.conn.execute('SELECT raw_json FROM jobs WHERE id=?', (job_id,)).fetchone()[0])
        raw['employer_path'] = '/companies/unrelated'
        self.conn.execute('UPDATE jobs SET raw_json=? WHERE id=?', (json.dumps(raw), job_id))
        self.conn.commit()
        current = next(entry for entry in self.call('work').json['items'] if entry['job']['id'] == job_id)
        data['fingerprint'] = current['fingerprint']
        self.assertEqual(self.call('description', data).status_code, 400)

    def test_catalog_adds_verified_hsbc_once_without_changing_settings(self):
        for _ in range(2):
            self.assertEqual(self.call('sync-catalog', {'sources': ['hsbc']}).status_code, 200)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM companies WHERE career_source='hsbc'").fetchone()[0], 1)
        self.assertEqual(self.call('sync-catalog', {'sources': ['unknown']}).status_code, 400)
        for source in ('clutch',):
            self.assertEqual(self.call('sync-catalog', {'sources': [source]}).status_code, 400)

    def test_catalog_enables_recovered_sources_in_place_without_changing_settings(self):
        sources = ('circle', 'microsoft', 'meta', 'paradox', 'futuresfirst', 'icici')
        self.conn.executemany(
            "INSERT INTO companies(name,ats_type,board_slug,career_source,active) VALUES(?,'greenhouse',?,?,0)",
            [(source, 'career-site-' + source, source) for source in sources])
        identities = dict(self.conn.execute("SELECT career_source,id FROM companies WHERE career_source IS NOT NULL"))
        self.conn.execute('INSERT INTO company_subscriptions VALUES(1,?,?)', (identities['circle'], NOW.isoformat()))
        self.conn.commit()
        settings = [tuple(row) for row in self.conn.execute('SELECT * FROM user_settings')]
        for _ in range(2):
            self.assertEqual(self.call('sync-catalog', {'sources': list(sources)}).status_code, 200)
        self.assertEqual(dict(self.conn.execute('SELECT career_source,id FROM companies WHERE career_source IS NOT NULL')), identities)
        self.assertEqual(dict(self.conn.execute('SELECT career_source,active FROM companies WHERE career_source IS NOT NULL')),
                         dict.fromkeys(sources, 1))
        self.assertEqual([tuple(row) for row in self.conn.execute('SELECT user_id,company_id FROM company_subscriptions')],
                         [(1, identities['circle'])])
        self.assertEqual([tuple(row) for row in self.conn.execute('SELECT * FROM user_settings')], settings)

    def test_catalog_reactivates_only_verified_worldwide_existing_sources(self):
        from backend import matching_tasks
        matching_tasks.enqueue(self.conn, 1, 'backlog', NOW)
        self.conn.execute("UPDATE matching_tasks SET status='complete' WHERE user_id=1")
        self.conn.executemany(
            "INSERT INTO companies(name,ats_type,board_slug,career_source,active) VALUES(?, 'greenhouse', ?, ?, 0)",
            [('CloudLinux', 'career-site-cloudlinux', 'cloudlinux'),
             ('HSBC', 'career-site-hsbc', 'hsbc')])
        self.conn.commit()
        self.assertEqual(self.call('sync-catalog', {'sources': ['cloudlinux', 'hsbc']}).status_code, 200)
        states = dict(self.conn.execute(
            "SELECT career_source,active FROM companies WHERE career_source IN ('cloudlinux','hsbc')"))
        self.assertEqual(states, {'cloudlinux': 1, 'hsbc': 0})
        self.assertEqual(self.conn.execute('SELECT status FROM matching_tasks WHERE user_id=1').fetchone()[0], 'pending')

    def test_partial_observations_preserve_other_hosted_jobs(self):
        company = self.call('companies').json['companies'][0]
        before = self.conn.execute('SELECT count(*) FROM jobs WHERE is_active=1').fetchone()[0]
        job = dict(external_id='sync-new', title='Software Engineer', location='Remote',
                   department=None, url='https://example.test/job', raw_json={'content': 'Python SQL'})
        payload = dict(company_id=company['id'], fingerprint=company['fingerprint'],
                       mode='observed', jobs=[job])
        self.assertEqual(self.call('observations', payload).status_code, 200)
        self.assertEqual(self.call('observations', payload).status_code, 200)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs WHERE is_active=1').fetchone()[0], before + 1)
        payload['fingerprint'] = '0' * 64
        self.assertEqual(self.call('observations', payload).status_code, 409)
        payload['fingerprint'] = company['fingerprint']
        payload['jobs'][0]['url'] = 'javascript:bad'
        self.assertEqual(self.call('observations', payload).status_code, 400)


class SyncTests(unittest.TestCase):
    def test_unavailable_description_does_not_block_following_hosted_score(self):
        import requests
        scorer, client = MagicMock(), MagicMock()
        def item(number):
            return dict(user={'id': 1}, job={'id': number, 'raw_json': '{}'}, company_name='Example', fingerprint='a'*64)
        client.call.side_effect = [dict(next=1, job_after=2, items=[item(1),item(2)]),
                                   dict(saved=True), dict(next=None, job_after=0, items=[])]
        with patch.object(sync_hosted.run_similarity.career_sources, 'prepare_job',
                          side_effect=[requests.HTTPError('private'), {'id':2, 'raw_json': '{}'}]), \
                self.assertLogs(sync_hosted.run_similarity.logger):
            self.assertEqual(sync_hosted.run_similarity.score_pending(client,time.monotonic()+300,scorer),1)
        scorer.score.assert_called_once()

    def test_maps_company_identity_and_never_transmits_local_ids_or_accounts(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.executescript('''CREATE TABLE companies(id,ats_type,board_slug,career_source,active);
            CREATE TABLE jobs(id,company_id,external_id,title,location,department,url,raw_json,is_active);
            INSERT INTO companies VALUES(7,'lever','example',NULL,1);''')
        conn.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?)',
                     (19,7,'stable-id','Engineer','Remote',None,'https://example.test/job',json.dumps({'content':'Python'}),1))
        client = MagicMock()
        client.call.side_effect = [dict(companies=[dict(id=123, ats_type='lever',board_slug='example',
            career_source=None,fingerprint='a'*64)]), dict(saved=1)]
        with patch.object(sync_hosted.local_embeddings, 'LocalScorer'), \
                patch.object(sync_hosted.run_similarity, 'score_pending', return_value=0) as score:
            self.assertTrue(sync_hosted.synchronize(conn,client,time.monotonic()+300,threading.Event()))
        route, payload = client.call.call_args.args
        self.assertEqual(route,'observations')
        self.assertEqual(payload['company_id'],123)
        self.assertEqual(payload['jobs'][0]['external_id'],'stable-id')
        self.assertNotIn('id',payload['jobs'][0])
        self.assertNotIn('user',payload)
        score.assert_called_once()
