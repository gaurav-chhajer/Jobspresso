"""Catalog queue recovery uses the existing fenced transfer receipts."""
from datetime import datetime
from contextlib import closing
import json
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
import zlib

import requests

from backend import catalog_ingestion
from scripts import catalog_recovery, run_cloud_worker as worker
from tests import test_catalog_ingestion as api_tests

NOW=api_tests.NOW


class CatalogRecoveryTests(unittest.TestCase):
    def setUp(self):
        api_tests.CatalogIngestionTests.setUp(self)
        clock=patch.object(catalog_recovery,'datetime')
        fake=clock.start();self.addCleanup(clock.stop)
        fake.now.return_value=NOW
        self.state=Path(self.directory.name)/'catalog_recovery.db'

    def call(self,route,data=None):
        return api_tests.CatalogIngestionTests.call(self,route,data)

    def board(self):
        return api_tests.CatalogIngestionTests.board(self)

    def hosted_client(self,drop_ack=False):
        owner=self
        class Client:
            observations=0
            lost=False
            def call(self,route,data=None):
                response=owner.call(route,data)
                if response.status_code!=200:
                    if response.status_code==409:raise worker.HostedInputsChanged('Changed synthetic inputs')
                    raise worker.HostedOperationError(response.status_code)
                if route=='observations':
                    self.observations+=1
                    if drop_ack and not self.lost:
                        self.lost=True
                        raise requests.Timeout('Synthetic acknowledgement loss')
                return response.json
        return Client()

    def jobs(self,board):
        return [dict(external_id='one',title='Software Engineer',location='Remote',department=None,
                     url=board['url']+'/1',raw_json=dict(catalog_platform=board['platform'],
                     catalog_board_url=board['url'],descriptionHtml='Python and SQL required')),
                dict(external_id='two',title='Senior Sales Manager',location='Remote',department=None,
                     url=board['url']+'/2',raw_json=dict(catalog_platform=board['platform'],
                     catalog_board_url=board['url'],descriptionHtml='Sales required'))]

    def round(self,client,jobs,stop=None):
        with patch.object(catalog_recovery.catalog_sources,'fetch',return_value=jobs) as fetch:
            result=catalog_recovery.run_round(client,time.monotonic()+1000,stop or threading.Event(),path=self.state)
        return result,fetch.call_count

    def test_roster_shortens_saved_deadlines_but_preserves_retries(self):
        with closing(catalog_recovery.connect(self.state)) as conn:
            url = 'https://jobs.ashbyhq.com/astra'
            for identity, source, state, due in [
                    (1, 'https://jobs.ashbyhq.com/other', 'saved', 0),
                    (2, url, 'saved', 86400),
                    (3, url, 'failed', 3600)]:
                conn.execute('INSERT INTO boards(board_id, configuration, state, due, last_success) '
                             'VALUES (?,?,?,?,?)', (identity, json.dumps(dict(url=source)), state,
                                                   due, '1970-01-01T00:00:00+00:00'))
            conn.commit()
            self.assertEqual([r[0] for r in catalog_recovery.roster_due_boards(conn,1799)], [1])
            self.assertEqual([r[0] for r in catalog_recovery.roster_due_boards(conn,1800)], [2,1])
            self.assertEqual([r[0] for r in catalog_recovery.roster_due_boards(
                conn,1800,roster_only=True)], [2])
            conn.execute("UPDATE boards SET report='{}' WHERE board_id=1")
            self.assertEqual([r[0] for r in catalog_recovery.roster_due_boards(
                conn,1800,roster_only=True)], [1,2])

    def test_roster_groups_activations_and_reports_with_a_final_partial_batch(self):
        urls={'https://jobs.ashbyhq.com/test-board-'+str(i) for i in range(17)}
        with self.conn:
            self.conn.executemany('INSERT INTO ats_board_catalog(platform,company_name,url,source_sha256,imported_at) VALUES(?,?,?,?,?)',
                                  [('ashby','Company '+str(i),url,'a'*64,NOW.isoformat())
                                   for i,url in enumerate(sorted(urls))])
        client=self.hosted_client()
        original=client.call
        calls=[]
        def record(route,data=None):
            if route=='catalog-batch':
                calls.append((data['operation'],len(data['items'])))
            return original(route,data)
        with patch.object(catalog_recovery.ats_board_catalog,'ROSTER_SOURCES',urls), \
                patch.object(catalog_recovery.catalog_sources,'fetch',return_value=[]), \
                patch.object(client,'call',side_effect=record), \
                patch.object(catalog_recovery.time,'monotonic',return_value=100):
            counts=catalog_recovery.run_round(client,1100,threading.Event(),path=self.state,roster_only=True)
        self.assertEqual(counts['saved'],17)
        self.assertEqual(calls,[('activate',16),('report',16),('activate',1),('report',1)])

    def test_lost_batch_report_ack_replays_without_reupload(self):
        board=self.board()
        client=self.hosted_client()
        original=client.call
        def lose_report(route,data=None):
            result=original(route,data)
            if route=='catalog-batch' and data['operation']=='report':
                raise requests.Timeout('Lost report reply')
            return result
        with patch.object(catalog_recovery.ats_board_catalog,'ROSTER_SOURCES',{board['url']}), \
                patch.object(catalog_recovery.catalog_sources,'fetch',return_value=self.jobs(board)) as fetch:
            with patch.object(client,'call',side_effect=lose_report):
                counts=catalog_recovery.run_round(client,time.monotonic()+1000,threading.Event(),
                                                  path=self.state,roster_only=True)
            self.assertEqual(counts['reporting'],1)
            with closing(catalog_recovery.connect(self.state)) as conn,conn:
                row=conn.execute('SELECT report,due,last_success FROM boards').fetchone()
                self.assertIsNotNone(row['report'])
                self.assertGreater(row['due'],time.time())
                self.assertIsNone(row['last_success'])
                conn.execute('UPDATE boards SET due=0')
            counts=catalog_recovery.run_round(client,time.monotonic()+1000,threading.Event(),
                                              path=self.state,roster_only=True)
            self.assertEqual(counts['saved'],1)
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(client.observations,1)

    def test_roster_batch_skips_only_acknowledged_unchanged_postings(self):
        board=self.board()
        client=self.hosted_client()
        jobs=self.jobs(board)
        def refresh():
            with closing(catalog_recovery.connect(self.state)) as conn, conn:
                conn.execute('UPDATE boards SET due=0')
            with patch.object(catalog_recovery.ats_board_catalog,'ROSTER_SOURCES',{board['url']}), \
                    patch.object(catalog_recovery.catalog_sources,'fetch',return_value=jobs):
                counts=catalog_recovery.run_round(client,time.monotonic()+1000,
                        threading.Event(),path=self.state,roster_only=True)
            self.assertEqual(counts.get('saved'),1)
        refresh()
        self.assertEqual(client.observations,1)
        refresh()
        self.assertEqual(client.observations,1)
        jobs[0]['raw_json']['descriptionHtml']='Updated Python and SQL requirements'
        refresh()
        self.assertEqual(client.observations,2)
        jobs.clear()
        refresh()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM jobs WHERE external_id='one' AND is_active=1").fetchone()[0],0)

    def test_missing_detail_keeps_valid_sibling_and_withholds_retirement(self):
        board=self.board()
        client=self.hosted_client()
        job=self.jobs(board)[0]
        missing=dict(job,external_id='broken',raw_json=dict(job['raw_json'],descriptionHtml=''))
        with patch.object(catalog_recovery,'reconcile') as reconcile:
            counts,_=self.round(client,[missing,job])
        reconcile.assert_not_called()
        self.assertEqual(counts,{'failed':1})
        self.assertEqual(client.observations,1)
        with closing(catalog_recovery.connect(self.state)) as conn:
            self.assertIsNone(conn.execute('SELECT last_success FROM boards').fetchone()[0])

    def test_cached_listing_changes_require_fresh_details(self):
        board=self.board()
        client=self.hosted_client()
        job=self.jobs(board)[0]
        listing=dict(job,raw_json=dict(job['raw_json'],listing_version='v1'))
        del listing['raw_json']['descriptionHtml']
        with patch.object(catalog_recovery.ats_board_catalog,'ROSTER_SOURCES',{board['url']}), \
                patch.object(catalog_recovery.catalog_sources,'fetch',return_value=[listing]), \
                patch.object(catalog_recovery.catalog_sources,'prepare_job',return_value=job) as prepare:
            for version in ['v1','v1','v1','v2']:
                listing['raw_json']['listing_version']=version
                with closing(catalog_recovery.connect(self.state)) as conn, conn:
                    conn.execute('UPDATE boards SET due=0')
                counts=catalog_recovery.run_round(client,time.monotonic()+1000,threading.Event(),
                                                  path=self.state,roster_only=True)
                self.assertEqual(counts.get('saved'),1)
        self.assertEqual(prepare.call_count,3)

    def test_all_source_jobs_are_accounted_but_only_eligible_jobs_are_hosted(self):
        board=self.board();client=self.hosted_client()
        counts,calls=self.round(client,self.jobs(board))
        self.assertEqual(counts,{'saved':1})
        self.assertEqual(calls,1)
        self.assertEqual(client.observations,1)
        record=self.conn.execute('SELECT * FROM ats_board_ingestion WHERE board_id=?',(board['id'],)).fetchone()
        self.assertEqual((record['listing_count'],record['eligible_count'],record['saved_count']),(2,1,1))
        self.assertEqual(record['state'],'verified')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs WHERE company_id=(SELECT company_id FROM ats_board_catalog WHERE id=?)',(board['id'],)).fetchone()[0],1)
        counts,calls=self.round(client,self.jobs(board))
        self.assertEqual(calls,0)
        self.assertEqual(client.observations,1)

    def test_invalid_continuation_cannot_commit_rows_or_advance_resume_cursor(self):
        board=self.board()
        class Client:
            def call(self,route):
                return dict(boards=[board],total=1,next=board['id']+1)
        with closing(catalog_recovery.connect(self.state)) as conn:
            with self.assertRaisesRegex(ValueError,'Invalid catalog continuation'):
                catalog_recovery.synchronize(conn,Client(),1000,threading.Event(),time.monotonic()+1000)
            self.assertEqual(conn.execute('SELECT count(*) FROM boards').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT count(*) FROM metadata').fetchone()[0],0)

    def test_lost_job_acknowledgement_is_reconciled_without_reupload(self):
        board=self.board();client=self.hosted_client(drop_ack=True)
        counts,_=self.round(client,self.jobs(board))
        self.assertEqual(counts,{'transferring':1})
        with closing(catalog_recovery.connect(self.state)) as conn, conn:
            self.assertIsNotNone(conn.execute('SELECT request FROM feeds').fetchone()[0])
            conn.execute('UPDATE boards SET due=0')
        counts,calls=self.round(client,self.jobs(board))
        self.assertEqual(calls,0)
        self.assertEqual(counts,{'saved':1})
        self.assertEqual(client.observations,1)
        self.assertEqual(self.conn.execute('SELECT state FROM ats_board_ingestion').fetchone()[0],'verified')

    def test_hosted_capacity_failure_retains_exact_local_payload_until_recovery(self):
        board=self.board();client=self.hosted_client()
        with patch.object(catalog_ingestion,'MAX_CATALOG_JOB_BYTES',1):
            counts,_=self.round(client,self.jobs(board))
        self.assertEqual(counts,{'transferring':1})
        with closing(catalog_recovery.connect(self.state)) as conn, conn:
            self.assertIsNotNone(conn.execute('SELECT payload FROM feeds').fetchone()[0])
            self.assertEqual(conn.execute('SELECT error FROM boards').fetchone()[0],'capacity_exceeded')
            conn.execute('UPDATE boards SET due=0')
        counts,calls=self.round(client,self.jobs(board))
        self.assertEqual(counts,{'saved':1})
        self.assertEqual(calls,0)

    def test_source_failure_cannot_retire_existing_jobs_or_claim_empty_success(self):
        board=self.board();client=self.hosted_client()
        failure=requests.Response();failure.status_code=404
        with patch.object(catalog_recovery.catalog_sources,'fetch',side_effect=requests.HTTPError(response=failure)):
            counts=catalog_recovery.run_round(client,time.monotonic()+1000,threading.Event(),path=self.state)
        self.assertEqual(counts,{'unavailable':1})
        self.assertEqual(self.conn.execute('SELECT state FROM ats_board_ingestion').fetchone()[0],'unavailable')
        self.assertEqual(client.observations,0)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs').fetchone()[0],2)

    def test_detail_404_does_not_mark_the_board_unavailable(self):
        self.board()
        client=self.hosted_client()
        failure=requests.Response()
        failure.status_code=404
        with patch.object(catalog_recovery.catalog_sources,'fetch',return_value=[]), \
                patch.object(catalog_recovery,'_description_stage',side_effect=requests.HTTPError(response=failure)):
            counts=catalog_recovery.run_round(client,time.monotonic()+1000,threading.Event(),path=self.state)
        self.assertEqual(counts,{'failed':1})
        self.assertEqual(client.observations,0)

    def test_cancelled_round_makes_no_external_calls_and_rejects_inventory_bombs(self):
        self.board();client=self.hosted_client();stop=threading.Event();stop.set()
        counts,calls=self.round(client,[],stop)
        self.assertEqual(counts,{})
        self.assertEqual(calls,0)
        for value in (b'broken',zlib.compress(b'{}'),zlib.compress(b'["same","same"]')):
            with self.subTest(value=value),self.assertRaises(ValueError):catalog_recovery.inventory_ids(value)
        with patch.object(catalog_recovery,'MAX_UNPACKED_INVENTORY_BYTES',2),self.assertRaises(ValueError):
            catalog_recovery.inventory_ids(zlib.compress(b'["one"]'))

    def test_complete_refetch_retires_absent_posting_but_retains_history(self):
        board=self.board();client=self.hosted_client();jobs=self.jobs(board)
        self.round(client,jobs)
        identity=self.conn.execute('SELECT id FROM jobs WHERE external_id=\'one\' AND company_id=(SELECT company_id FROM ats_board_catalog WHERE id=?)',(board['id'],)).fetchone()[0]
        with closing(catalog_recovery.connect(self.state)) as conn, conn:conn.execute('UPDATE boards SET due=0')
        counts,_=self.round(client,[])
        self.assertEqual(counts,{'saved':1})
        self.assertEqual(self.conn.execute('SELECT is_active FROM jobs WHERE id=?',(identity,)).fetchone()[0],0)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM jobs WHERE id=?',(identity,)).fetchone()[0],1)


if __name__=='__main__':unittest.main()
