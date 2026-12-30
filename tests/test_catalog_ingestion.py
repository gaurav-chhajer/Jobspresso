"""Catalog routing remains authenticated, bounded, additive and quota aware."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from backend import catalog_ingestion
from tests import test_cloud_worker

NOW=datetime(2026,12,3,12,tzinfo=timezone.utc)


class CatalogIngestionTests(unittest.TestCase):
    def setUp(self):
        test_cloud_worker.CloudEndpointTests.setUp(self)
        clock=patch.object(catalog_ingestion,'datetime')
        fake=clock.start()
        self.addCleanup(clock.stop)
        fake.now.return_value=NOW
        fake.fromisoformat.side_effect=datetime.fromisoformat

    def call(self,route,data=None):
        return test_cloud_worker.CloudEndpointTests.call(self,route,data)

    def board(self,platform='bamboohr',url='https://catalog-acme.bamboohr.com/careers'):
        identity=self.conn.execute('INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at) VALUES(?,?,?,?,?)',
                                   (platform,'Catalog Acme',url,'a'*64,NOW.isoformat())).lastrowid
        self.conn.commit()
        return next(row for row in self.call('catalog-boards').json['boards'] if row['id']==identity)

    def activate(self,board):
        response=self.call('catalog-activate',dict(board_id=board['id'],fingerprint=board['fingerprint'],listing_count=1))
        self.assertEqual(response.status_code,200,response.json)
        return response.json

    def report(self,board,**changes):
        data=dict(board_id=board['id'],fingerprint=board['fingerprint'],state='verified',listing_count=1,
                  eligible_count=0,saved_count=0,error_code='',fetched_at=NOW.isoformat(),profile_fingerprint='b'*64,inventory_digest='c'*64)
        return self.call('catalog-report',dict(data,**changes))

    def test_lever_inventory_extension_is_additive_and_repeatable(self):
        from backend import ats_board_catalog
        root = Path(__file__).resolve().parents[1]
        sql = (root / 'backend/migrations/085_refresh_lever_boards.sql').read_text(encoding='utf-8')
        self.assertEqual(self.call('catalog-boards').json['total'], 0)
        self.board('lever', 'https://jobs.lever.co/futo-org')
        for _ in range(2):
            self.conn.execute(sql)
            self.conn.commit()
        rows = dict(self.conn.execute('SELECT url,company_name FROM ats_board_catalog'))
        self.assertEqual(rows['https://jobs.lever.co/futo-org'], 'Catalog Acme')
        self.assertEqual(len(rows), 5)
        self.assertTrue(rows.keys() <= ats_board_catalog.ROSTER_SOURCES)
        self.assertEqual(self.call('catalog-boards?roster=1').json['total'], 5)

    def test_roster_pages_only_include_scheduled_boards(self):
        self.board()
        scheduled=self.board('ashby','https://jobs.ashbyhq.com/astra')
        page=self.call('catalog-boards?after=0&roster=1').json
        self.assertEqual(page['total'],1)
        self.assertEqual(page['boards'],[scheduled])
        self.assertEqual(self.call('catalog-boards?after=0').json['total'],2)

    def test_batches_fence_each_board_and_bound_requests(self):
        board = self.board()
        item = dict(board_id=board['id'], fingerprint=board['fingerprint'], listing_count=1)
        for items in ([], [item] * 17):
            self.assertEqual(self.call('catalog-batch', dict(operation='activate',items=items)).status_code,400)
        reply = self.call('catalog-batch',dict(operation='activate',
                          items=[dict(item,fingerprint='0'*64),None,item]))
        self.assertEqual([r['status'] for r in reply.json['results']], [409,400,200])
        report = dict(item,state='verified',eligible_count=0,saved_count=0,error_code='',
                      fetched_at=NOW.isoformat(),profile_fingerprint='b'*64,inventory_digest='c'*64)
        reply = self.call('catalog-batch',dict(operation='report',items=[report]))
        self.assertEqual(reply.json['results'][0]['result'],dict(saved=True,page=dict(jobs=[],next=None)))

    def test_catalog_auth_pagination_and_legacy_limit_stay_separate(self):
        baseline=self.call('companies').json
        for number in range(205):
            identity=self.conn.execute('INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at) VALUES(?,?,?,?,?)',
                                       ('ashby','Catalog '+str(number),'https://jobs.ashbyhq.com/catalog-'+str(number),'a'*64,NOW.isoformat())).lastrowid
            company=self.conn.execute("INSERT INTO companies(name,ats_type,board_slug,catalog_board_id) VALUES(?,'ashby',?,?)",
                                      ('Catalog '+str(number),'https://jobs.ashbyhq.com/catalog-'+str(number),identity)).lastrowid
            self.conn.execute('UPDATE ats_board_catalog SET company_id=? WHERE id=?',(company,identity))
        self.conn.commit()
        seen=[];after=0
        while True:
            response=self.call('catalog-boards?after='+str(after))
            self.assertEqual(response.status_code,200)
            value=response.json
            self.assertLessEqual(len(value['boards']),100)
            seen.extend(row['id'] for row in value['boards'])
            if value['next'] is None:break
            self.assertGreater(value['next'],after)
            after=value['next']
        self.assertEqual(len(set(seen)),205)
        self.assertEqual(self.call('companies').json,baseline)
        self.assertEqual(self.client.get('/internal/worker/catalog-boards').status_code,401)

    def test_activation_uses_real_platform_and_is_idempotent_and_fenced(self):
        board=self.board()
        before=self.conn.execute('SELECT count(*) FROM companies').fetchone()[0]
        first=self.activate(board)
        second=self.activate(board)
        self.assertEqual(first,second)
        self.assertEqual(first['company']['ats_type'],'bamboohr')
        self.assertFalse(first['managed_by_legacy'])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM companies').fetchone()[0],before+1)
        self.assertEqual(self.call('catalog-activate',dict(board_id=board['id'],fingerprint='0'*64,listing_count=1)).status_code,409)
        self.conn.execute('UPDATE companies SET active=0 WHERE id=?',(first['company']['id'],));self.conn.commit()
        self.assertTrue(self.activate(board)['disabled'])
        self.assertEqual(self.conn.execute('SELECT active FROM companies WHERE id=?',(first['company']['id'],)).fetchone()[0],0)

    def test_existing_native_identity_is_linked_without_altering_it(self):
        board=self.board('lever','https://jobs.lever.co/alpha')
        before=tuple(self.conn.execute('SELECT * FROM companies WHERE id=1').fetchone())
        result=self.activate(board)
        self.assertTrue(result['managed_by_legacy'])
        self.assertEqual(result['company']['id'],1)
        self.assertEqual(tuple(self.conn.execute('SELECT * FROM companies WHERE id=1').fetchone()),before)

    def test_profiles_exclude_resume_and_account_credentials_and_preserve_subscription_scope(self):
        self.conn.execute('INSERT INTO user_settings(user_id,subscriptions_configured) VALUES(1,1)')
        self.conn.execute('INSERT INTO company_subscriptions VALUES(1,1,?)',(NOW.isoformat(),));self.conn.commit()
        response=self.call('catalog-profiles')
        self.assertEqual(response.status_code,200,response.json)
        profile=response.json['profiles'][0]
        self.assertTrue(profile['selected'])
        self.assertEqual(profile['company_ids'],[1])
        self.assertEqual(set(profile['user']),{'id','preferences_json','_admin_india_only'})
        for field in ('resume_text','email','password_hash','Python resume'):
            self.assertNotIn(field,response.get_data(as_text=True))

    def test_reports_preserve_success_on_failure_and_reject_false_coverage(self):
        board=self.board()
        self.assertEqual(self.report(board).status_code,200)
        self.assertEqual(self.report(board,eligible_count=1,saved_count=0).status_code,400)
        self.assertEqual(self.report(board,fetched_at=(NOW-timedelta(seconds=1)).isoformat()).status_code,409)
        later=NOW+timedelta(seconds=10)
        self.assertEqual(self.report(board,state='failed',error_code='network_error',fetched_at=later.isoformat()).status_code,200)
        row=self.conn.execute('SELECT * FROM ats_board_ingestion WHERE board_id=?',(board['id'],)).fetchone()
        self.assertEqual(row['state'],'failed')
        self.assertEqual(row['last_success_at'],NOW.isoformat())
        for changes in (dict(fetched_at='2026-12-03T12:00:00'),dict(fetched_at=(NOW+timedelta(days=1)).isoformat()),
                        dict(error_code='private response body'),dict(listing_count=True),dict(profile_fingerprint='invalid')):
            with self.subTest(changes=changes):self.assertEqual(self.report(board,**changes).status_code,400)

    def test_catalog_transfer_requires_full_source_evidence_and_obeys_quota(self):
        board=self.board()
        company=self.activate(board)['company']
        job=dict(external_id='one',title='Software Engineer',location='India',url=board['url']+'/1',
                 raw_json=dict(catalog_platform='bamboohr',catalog_board_url=board['url'],descriptionHtml='Python required'))
        payload=dict(company_id=company['id'],fingerprint=company['fingerprint'],mode='observed',jobs=[job])
        with patch.object(catalog_ingestion,'MAX_CATALOG_JOB_BYTES',1):
            self.assertEqual(self.call('observations',payload).status_code,507)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs WHERE company_id=?',(company['id'],)).fetchone()[0],0)
        self.assertEqual(self.call('observations',payload).status_code,200)
        self.assertEqual(self.call('observations',payload).status_code,200)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs WHERE company_id=?',(company['id'],)).fetchone()[0],1)
        job['raw_json'].pop('descriptionHtml')
        self.assertEqual(self.call('observations',payload).status_code,400)

    def test_migration_retains_foreign_key_enforcement_and_platform_validation(self):
        self.conn.execute('PRAGMA foreign_keys=ON')
        self.assertEqual(self.conn.execute('PRAGMA foreign_keys').fetchone()[0],1)
        self.assertEqual(self.conn.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(len(self.conn.execute('PRAGMA table_info(companies)').fetchall()),36)
        for platform in ('bamboohr','recruitee','smartrecruiters','workable','workday'):
            self.conn.execute('INSERT INTO companies(name,ats_type,board_slug) VALUES(?,?,?)',('Synthetic',platform,'synthetic'))
            self.conn.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO companies(name,ats_type,board_slug) VALUES('Synthetic','invalid','synthetic')")

    def test_catalog_health_uses_source_time_without_masking_stopped_legacy_worker(self):
        from backend import worker_health
        board=self.board()
        company=self.activate(board)['company']
        old=(NOW-timedelta(hours=2)).isoformat()
        self.conn.execute("INSERT INTO worker_health(worker,company_id,state,updated_at) VALUES('fetch',0,'running',?)",(old,))
        self.conn.commit()
        self.assertEqual(self.report(board).status_code,200)
        health=worker_health.observations(self.conn,NOW)
        self.assertEqual(health[('fetch',company['id'])]['display_state'],'Success')
        self.assertEqual(health[('fetch',0)]['display_state'],'Stale')
        health=worker_health.observations(self.conn,NOW+timedelta(hours=48,seconds=1))
        self.assertEqual(health[('fetch',company['id'])]['display_state'],'Stale')
        self.assertEqual(self.report(board,state='failed',saved_count=0,error_code='network_error').status_code,200)
        health=worker_health.observations(self.conn,NOW)
        self.assertEqual(health[('fetch',company['id'])]['display_state'],'Failed')
        self.assertEqual(health[('fetch',company['id'])]['last_success_at'],NOW.isoformat())


if __name__=='__main__':unittest.main()
