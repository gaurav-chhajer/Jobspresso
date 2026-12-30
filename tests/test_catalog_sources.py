"""Deterministic catalog adapter and source-boundary regression fixtures."""
import json
import threading
import unittest
from unittest.mock import MagicMock, patch

import requests

from backend import catalog_sources as sources


class CatalogSourceTests(unittest.TestCase):
    def board(self,platform):
        urls = dict(ashby='https://jobs.ashbyhq.com/acme',greenhouse='https://boards.greenhouse.io/acme',
                    lever='https://jobs.eu.lever.co/acme',bamboohr='https://acme.bamboohr.com/careers',
                    recruitee='https://acme.recruitee.com',smartrecruiters='https://jobs.smartrecruiters.com/Acme',
                    workable='https://apply.workable.com/acme',workday='https://acme.wd1.myworkdayjobs.com/External')
        return dict(platform=platform,url=urls[platform])

    def fetch(self,platform,payload):
        with patch.object(sources.time,'monotonic',return_value=10), \
                patch.object(sources.CatalogFeed,'request',return_value=payload if isinstance(payload,str) else json.dumps(payload)), \
                patch.object(sources.CatalogFeed,'close') as close:
            rows = sources.fetch(self.board(platform),100)
        close.assert_called_once()
        return rows

    def test_native_public_feeds_and_regional_lever(self):
        description='<p>Python required</p>'
        cases = dict(
            ashby=dict(jobs=[dict(id='a',title='Engineer',jobUrl='https://jobs.ashbyhq.com/acme/a',
                                 descriptionHtml=description,location='India')]),
            greenhouse=dict(meta=dict(total=1),jobs=[dict(id=1,title='Engineer',absolute_url='https://boards.greenhouse.io/acme/jobs/1',
                                                          content=description,location=dict(name='India'))]),
            lever=[dict(id='a',text='Engineer',hostedUrl='https://jobs.eu.lever.co/acme/a',description=description,
                        categories=dict(location='India'),lists=[dict(content='Qualifications')])])
        for platform,payload in cases.items():
            with self.subTest(platform=platform):
                rows=self.fetch(platform,payload)
                self.assertEqual(len(rows),1)
                self.assertIn(description,rows[0]['raw_json']['descriptionHtml'])
                self.assertEqual(rows[0]['raw_json']['catalog_platform'],platform)
                self.assertEqual(len(rows[0]['raw_json']['listing_version']),64)
        with patch.object(sources.time,'monotonic',return_value=10):
            feed=sources.CatalogFeed(self.board('lever'),100)
        self.addCleanup(feed.close)
        self.assertEqual(feed.origin,'https://api.eu.lever.co')

    def test_lever_keeps_open_posting_when_publisher_omits_description(self):
        row = self.fetch('lever', [
            dict(id='a', text='Engineer', hostedUrl='https://jobs.eu.lever.co/acme/a',
                 description=' ', lists=[dict(content='')])
        ])[0]
        self.assertEqual(row['external_id'], 'a')
        self.assertNotIn('descriptionHtml', row['raw_json'])
        with patch.object(sources.time,'monotonic',return_value=10), \
                self.assertRaisesRegex(ValueError,'Full catalog description missing'):
            sources.prepare_job(self.board('lever'),row,100)

    def test_bamboo_listing_and_identity_checked_details(self):
        row=self.fetch('bamboohr',dict(result=[dict(id='1',jobOpeningName='Engineer',atsLocation=dict(city='Pune',country='India'))]))[0]
        self.assertNotIn('descriptionHtml',row['raw_json'])
        detail=dict(result=dict(jobOpening=dict(jobOpeningShareUrl=row['url'],jobOpeningName='Engineer',description='Full requirements')))
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',return_value=detail):
            prepared=sources.prepare_job(self.board('bamboohr'),row,100)
        self.assertEqual(prepared['raw_json']['descriptionHtml'],'Full requirements')
        self.assertNotIn('descriptionHtml',row['raw_json'])

    def test_recruitee_uses_public_xml_and_preserves_both_description_sections(self):
        xml='<offers><offer><id>1</id><title>Engineer</title><careers_url>https://acme.recruitee.com/o/engineer</careers_url><description><![CDATA[<p>Responsibilities</p>]]></description><requirements>Python required</requirements></offer></offers>'
        row=self.fetch('recruitee',xml)[0]
        self.assertIn('Responsibilities',row['raw_json']['descriptionHtml'])
        self.assertIn('Python required',row['raw_json']['descriptionHtml'])
        for invalid in ('<offers>', '<jobs/>', '<!DOCTYPE offers><offers/>', '<offers><invalid/></offers>'):
            with self.subTest(xml=invalid),self.assertRaises(ValueError):
                self.fetch('recruitee',invalid)

    def test_workable_merges_locations_and_rejects_conflicting_records(self):
        item=dict(shortcode='AB12',title='Engineer',application_url='https://apply.workable.com/acme/j/AB12',
                  description='Python required',locations=[dict(city='Pune',country='India')],employment_type='')
        rows=self.fetch('workable',dict(jobs=[item,dict(item,locations=[dict(city='Delhi',country='India')])]))
        self.assertEqual(len(rows),1)
        self.assertIn('Pune',rows[0]['location'])
        self.assertIn('Delhi',rows[0]['location'])
        self.assertNotIn('employmentType',rows[0]['raw_json'])
        with self.assertRaises(ValueError):
            self.fetch('workable',dict(jobs=[item,dict(item,description='Changed')]))

    def test_workday_and_smartrecruiters_reconcile_final_count_and_ids(self):
        workday=dict(total=2,jobPostings=[dict(title='Engineer',externalPath='/job/India/Engineer_JR1',locationsText='India')])
        second=dict(total=0,jobPostings=[dict(title='Developer',externalPath='/job/India/Developer_JR2')])
        smart=dict(totalFound=1,content=[dict(id='1',name='Engineer',company=dict(identifier='Acme'),location=dict(fullLocation='India'))])
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',side_effect=[workday,second,workday]):
            rows=sources.fetch(self.board('workday'),100)
        self.assertEqual([row['external_id'] for row in rows],['JR1','JR2'])
        self.assertEqual(rows[0]['raw_json']['catalog_detail_path'],'/wday/cxs/acme/External/job/India/Engineer_JR1')
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',side_effect=[smart,smart]):
            rows=sources.fetch(self.board('smartrecruiters'),100)
        self.assertEqual(rows[0]['external_id'],'1')

    def test_unpublished_workday_row_advances_cursor_without_inventing_a_job(self):
        page=dict(total=4,jobPostings=[dict(title='Engineer',externalPath='/job/Engineer_JR1'),
                                     dict(externalPath='/job/NoTitle_JR3'),
                                     dict(bulletFields=['R-123'])])
        second=dict(total=0,jobPostings=[dict(title='Analyst',externalPath='/job/Analyst_JR2')])
        coverage={}
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(
                sources.CatalogFeed,'json',side_effect=[page,second,page]) as request:
            jobs=sources.fetch(self.board('workday'),100,coverage=coverage)
        self.assertEqual([j['external_id'] for j in jobs],['JR1','JR2'])
        self.assertEqual(request.call_args_list[1].kwargs['data']['offset'],3)
        self.assertEqual(coverage,{'unpublished':2})

    def test_repeated_workday_path_retains_distinct_observations_with_incomplete_coverage(self):
        item=dict(title='Engineer',externalPath='/job/Engineer_JR1')
        page=dict(total=2,jobPostings=[item,item])
        coverage={}
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(
                sources.CatalogFeed,'json',return_value=page):
            jobs=sources.fetch(self.board('workday'),100,coverage=coverage)
            with self.assertRaises(ValueError):
                sources.fetch(self.board('workday'),100)
        self.assertEqual(len(jobs),1)
        self.assertEqual(coverage,{'repeated':1})

    def test_pagination_duplicates_drift_and_wrong_employers_fail_closed(self):
        item=dict(id='1',name='Engineer',company=dict(identifier='Acme'),location={})
        for pages in ([dict(totalFound=2,content=[item]),dict(totalFound=2,content=[item])],
                      [dict(totalFound=2,content=[item]),dict(totalFound=3,content=[])],
                      [dict(totalFound=1,content=[dict(item,company=dict(identifier='Other'))])],
                      [dict(totalFound=1,content=[item]),dict(totalFound=1,content=[dict(item,id='2')])]):
            with self.subTest(pages=pages),patch.object(sources.time,'monotonic',return_value=10), \
                    patch.object(sources.CatalogFeed,'json',side_effect=pages),self.assertRaises(ValueError):
                sources.fetch(self.board('smartrecruiters'),100)

    def test_workday_root_is_not_guessed_and_encoded_site_is_not_double_encoded(self):
        root=dict(platform='workday',url='https://acme.wd1.myworkdayjobs.com')
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json') as request:
            with self.assertRaises(sources.BoardConfigurationRequired):sources.fetch(root,100)
        request.assert_not_called()
        board=dict(platform='workday',url='https://acme.wd1.myworkdayjobs.com/External%20')
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',return_value=dict(total=0,jobPostings=[])) as request:
            self.assertEqual(sources.fetch(board,100),[])
        self.assertIn('/External%20/jobs',request.call_args.args[0])
        self.assertNotIn('%2520',request.call_args.args[0])

    def test_invalid_inputs_empty_feeds_and_cancellation(self):
        for platform,payload in (('ashby',dict(jobs=[])),('greenhouse',dict(meta=dict(total=0),jobs=[])),
                                 ('lever',[]),('bamboohr',dict(result=[])),('recruitee','<offers/>'),('workable',dict(jobs=[]))):
            with self.subTest(platform=platform):self.assertEqual(self.fetch(platform,payload),[])
        for deadline in (float('nan'),float('inf'),0,None):
            with self.subTest(deadline=deadline),self.assertRaises(ValueError):sources.fetch(self.board('ashby'),deadline)
        stop=threading.Event();stop.set()
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'request') as request, \
                self.assertRaises(RuntimeError):sources.fetch(self.board('ashby'),100,stop)
        request.assert_not_called()
        with self.assertRaises(ValueError):sources.fetch(dict(platform='ashby',url='https://evil.example/acme'),100)

    def test_failed_network_closes_session_and_missing_description_never_succeeds(self):
        with patch.object(sources.time,'monotonic',return_value=10), \
                patch.object(sources.CatalogFeed,'request',side_effect=requests.Timeout), \
                patch.object(sources.CatalogFeed,'close') as close,self.assertRaises(requests.Timeout):
            sources.fetch(self.board('ashby'),100)
        close.assert_called_once()
        with self.assertRaises(ValueError):
            self.fetch('ashby',dict(jobs=[dict(id='a',title='Engineer',jobUrl='https://jobs.ashbyhq.com/acme/a',descriptionHtml='')]))

    def test_response_and_inventory_limits_and_redirect_rejection(self):
        with patch.object(sources.time,'monotonic',return_value=10):
            feed=sources.CatalogFeed(self.board('ashby'),100)
        self.addCleanup(feed.close)
        response=MagicMock(status_code=200)
        response.iter_content.return_value=[b'1234']
        session=MagicMock()
        session.request.return_value.__enter__.return_value=response
        feed.session.close()
        feed.session=session
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources,'MAX_RESPONSE_BYTES',3),self.assertRaises(ValueError):
            feed._request_once(feed.origin+'/posting-api/job-board/acme',None,None,90)
        self.assertFalse(session.request.call_args.kwargs['allow_redirects'])
        self.assertNotIn('verify',session.request.call_args.kwargs)
        response.status_code=302
        with self.assertRaises(ValueError):feed._request_once(feed.origin,None,None,90)
        item=dict(id='a',title='Engineer',jobUrl='https://jobs.ashbyhq.com/acme/a',descriptionHtml='Python')
        with self.assertRaises(ValueError):self.fetch('ashby',dict(jobs=[item,item]))
        with patch.object(sources,'MAX_BOARD_JOBS',1),self.assertRaises(ValueError):
            self.fetch('ashby',dict(jobs=[item,dict(item,id='b')]))

    def test_workday_detail_preserves_all_locations_and_checks_identity(self):
        page=dict(total=1,jobPostings=[dict(title='Engineer',externalPath='/job/India/Engineer_JR1',locationsText='2 Locations')])
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',return_value=page):
            row=sources.fetch(self.board('workday'),100)[0]
        self.assertIsNone(row['location'])
        value=dict(jobPostingInfo=dict(jobReqId='JR1',title='Engineer',jobDescription='Python required',
                                      location='Pune, India',additionalLocations=['London, UK'],timeType='Full time'))
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',return_value=value):
            prepared=sources.prepare_job(self.board('workday'),row,100)
        self.assertEqual(prepared['location'],'Pune, India; London, UK')
        self.assertEqual(prepared['raw_json']['employmentType'],'Full time')
        value['jobPostingInfo']['jobReqId']='OTHER'
        with patch.object(sources.time,'monotonic',return_value=10),patch.object(sources.CatalogFeed,'json',return_value=value),self.assertRaises(ValueError):
            sources.prepare_job(self.board('workday'),row,100)

    def test_wells_fargo_numbered_posting_requires_the_exact_official_detail(self):
        board = {'platform': 'workday', 'url': 'https://wf.wd1.myworkdayjobs.com/wellsfargojobs'}
        path = '/job/City/Engineer_R-123456-1'
        page = dict(total=1, jobPostings=[dict(title='Engineer', externalPath=path, locationsText='City')])
        with patch.object(sources.time, 'monotonic', return_value=10), \
                patch.object(sources.CatalogFeed, 'json', return_value=page):
            row = sources.fetch(board, 100)[0]
        detail = dict(jobReqId='R-123456', title='Engineer', jobDescription='Python required',
                      location='City', externalUrl='https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs' + path)
        with patch.object(sources.time, 'monotonic', return_value=10), \
                patch.object(sources.CatalogFeed, 'json', return_value={'jobPostingInfo': detail}):
            prepared = sources.prepare_job(board, row, 100)
        self.assertEqual(prepared['external_id'], 'R-123456-1')
        self.assertEqual(prepared['raw_json']['descriptionHtml'], 'Python required')
        for altered in ({'jobReqId': 'R-123457'}, {'title': 'Other role'},
                        {'externalUrl': detail['externalUrl'].replace('Engineer_', 'Other_')}):
            with self.subTest(altered=altered), patch.object(sources.time, 'monotonic', return_value=10), \
                    patch.object(sources.CatalogFeed, 'json', return_value={'jobPostingInfo': dict(detail, **altered)}):
                with self.assertRaisesRegex(ValueError, 'candidate identity changed'):
                    sources.prepare_job(board, row, 100)


if __name__=='__main__':
    unittest.main()
