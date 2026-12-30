"""Offline verification of public feed shapes and snapshot safety."""

import json
import threading
import unittest
from unittest.mock import MagicMock, patch

import requests

from backend import career_sources as sources


class CareerSourceTests(unittest.TestCase):
    def test_oracle_short_pages_advance_by_returned_source_records(self):
        first = dict(items=[dict(TotalJobsCount=3, requisitionList=[dict(Id='1', Title='Engineer'),
                                                                  dict(Id='2', Title='Analyst')])])
        last = dict(items=[dict(TotalJobsCount=3, requisitionList=[dict(Id='3', Title='Developer')])])
        with patch.object(sources.Feed, 'json', side_effect=[first, last]) as request:
            rows = sources.fetch('jpmorgan', require_complete=True)
        self.assertEqual([row['external_id'] for row in rows], ['1', '2', '3'])
        self.assertIn('offset=2', request.call_args.kwargs['params']['finder'])

    def test_cancelled_source_does_not_start_listing_and_closes_session(self):
        stop = threading.Event()
        stop.set()
        with patch.object(sources.requests, 'Session') as session, \
                patch.object(sources, '_listings') as listings:
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                sources.fetch('wipro', stop=stop)
        listings.assert_not_called()
        session.return_value.request.assert_not_called()
        session.return_value.close.assert_called_once()
        with patch.object(sources.requests, 'Session') as session:
            with self.assertRaises(ValueError):
                sources.fetch('wipro', stop=object())
        session.assert_not_called()

    def test_cancellation_interrupts_retry_wait_without_replaying(self):
        response = requests.Response()
        response.status_code = 429
        response.headers['Retry-After'] = '300'
        for error, delay in ((requests.HTTPError(response=response), 300), (requests.Timeout(), 1)):
            stop = threading.Event()
            feed = sources.Feed('wipro', 1000, stop=stop)
            try:
                def cancel(seconds):
                    stop.set()
                    return True
                with patch.object(feed, '_request_once', side_effect=error) as request, \
                        patch.object(sources.time, 'monotonic', return_value=0), \
                        patch.object(stop, 'wait', side_effect=cancel) as waiting:
                    with self.assertRaisesRegex(RuntimeError, 'stopped'):
                        feed.request('/jobs')
                request.assert_called_once()
                waiting.assert_called_once_with(delay)
            finally:
                feed.close()

    def test_cancellation_during_stream_closes_response_without_retry(self):
        stop = threading.Event()
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200

        def chunks(size):
            yield b'{'
            stop.set()
            yield b'}'

        response.iter_content.side_effect = chunks
        feed = sources.Feed('wipro', 1000, stop=stop)
        try:
            with patch.object(feed.session, 'request', return_value=response) as request, \
                    patch.object(sources.time, 'monotonic', return_value=0):
                with self.assertRaisesRegex(RuntimeError, 'stopped'):
                    feed.request('/jobs')
            request.assert_called_once()
            response.__exit__.assert_called_once()
        finally:
            feed.close()

    def test_cancellation_after_listing_does_not_return_a_partial_feed(self):
        stop = threading.Event()

        def listings(feed, rows, **kwargs):
            rows.append(dict(external_id='one', title='Engineer', raw_json={}))
            stop.set()

        with patch.object(sources, '_listings', side_effect=listings), \
                patch.object(sources.requests, 'Session') as session:
            with self.assertRaisesRegex(RuntimeError, 'stopped'):
                sources.fetch('wipro', coverage={}, stop=stop)
        session.return_value.close.assert_called_once()

    def test_salesforce_categories_reconcile_unique_jobs_and_global_count(self):
        def posting(identifier):
            return dict(title='Engineer', externalPath='/job/India/Engineer_' + str(identifier))
        first = dict(total=22, jobPostings=[posting(1)], facets=[dict(
            facetParameter='jobFamilyGroup', values=[dict(id='engineering', count=11), dict(id='sales', count=11)])])
        pages = [first, dict(total=11, jobPostings=[posting(i) for i in range(1, 12)]),
                 dict(total=11, jobPostings=[posting(i) for i in range(12, 23)]), dict(total=22)]
        with patch.object(sources.Feed, 'json', side_effect=pages) as request:
            jobs = sources.fetch('salesforce', require_complete=True)
        self.assertEqual(len(jobs), 22)
        self.assertEqual([call.kwargs['data']['appliedFacets'] for call in request.call_args_list],
                         [{}, {'jobFamilyGroup': ['engineering']}, {'jobFamilyGroup': ['sales']}, {}])
        repeated = json.loads(json.dumps(pages[1]))
        repeated['jobPostings'][0] = posting(2)
        with patch.object(sources.Feed, 'json', side_effect=[first, repeated, pages[1], pages[2], pages[3]]):
            self.assertEqual(len(sources.fetch('salesforce', require_complete=True)), 22)
        nameless = json.loads(json.dumps(pages[1]))
        nameless['jobPostings'][0] = {'bulletFields': ['JR368617']}
        coverage = {}
        with patch.object(sources.Feed, 'json', side_effect=[first, nameless, nameless, pages[2], pages[3]]):
            jobs = sources.fetch('salesforce', coverage=coverage)
        self.assertEqual(len(jobs), 21)
        self.assertEqual(coverage, {'complete': False})
        self.assertIn('22', {job['external_id'] for job in jobs})
        with patch.object(sources.Feed, 'json', side_effect=[first, nameless]):
            with self.assertRaises(ValueError):
                sources.fetch('salesforce', require_complete=True)
        for invalid in ('missing_category', 'overlap', 'duplicate', 'changed_total', 'bad_counts'):
            altered = json.loads(json.dumps(pages))
            if invalid == 'missing_category':
                altered[0]['facets'] = []
            elif invalid == 'overlap':
                altered[2]['jobPostings'][0] = posting(1)
            elif invalid == 'duplicate':
                altered[1]['jobPostings'][0] = posting(2)
            elif invalid == 'changed_total':
                altered[3]['total'] = 23
            else:
                altered[0]['facets'][0]['values'][0]['count'] = 12
            with self.subTest(invalid=invalid), patch.object(sources.Feed, 'json', side_effect=altered):
                with self.assertRaises(ValueError):
                    sources.fetch('salesforce', require_complete=True)

    def test_source_transient_http_recovery_respects_cooldown_and_deadline(self):
        for status, retry, expected in ((429, '12', 12), (503, 'invalid private header', 5),
                                         (502, 'Thu, 01 Jan 1970 00:00:20 GMT', 20)):
            rejected = requests.Response()
            rejected.status_code = status
            rejected.headers['Retry-After'] = retry
            error = requests.HTTPError(response=rejected)
            feed = sources.Feed('netflix', 100)
            try:
                with patch.object(feed, '_request_once', side_effect=[error, '{}']) as request, \
                        patch.object(sources.time, 'monotonic', return_value=0), \
                        patch.object(sources.time, 'time', return_value=0), \
                        patch.object(sources.time, 'sleep') as sleep:
                    self.assertEqual(feed.request('/api/apply/v2/jobs'), '{}')
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once_with(expected)
                rejected.headers['Retry-After'] = '1000'
                with patch.object(feed, '_request_once', side_effect=error) as request, \
                        patch.object(sources.time, 'monotonic', return_value=0), \
                        patch.object(sources.time, 'sleep') as sleep:
                    with self.assertRaises(requests.HTTPError):
                        feed.request('/api/apply/v2/jobs')
                request.assert_called_once()
                sleep.assert_not_called()
            finally:
                feed.close()

    def test_source_http_recovery_is_bounded_and_preserves_permanent_rejections(self):
        for status, attempts in ((429, 3), (503, 3), (403, 1), (404, 1)):
            response = requests.Response()
            response.status_code = status
            feed = sources.Feed('netflix', 100)
            try:
                with patch.object(feed, '_request_once', side_effect=requests.HTTPError(response=response)) as request, \
                        patch.object(sources.time, 'monotonic', return_value=0), \
                        patch.object(sources.time, 'sleep') as sleep:
                    with self.assertRaises(requests.HTTPError):
                        feed.request('/api/apply/v2/jobs')
                self.assertEqual(request.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)
            finally:
                feed.close()

    def test_netflix_uses_ordinary_search_without_default_recommendations(self):
        def response(path, *, params):
            if path.endswith('/open'):
                return {identifier: True for identifier in params['pids'].split(',')}
            first = params['start'] == 0
            ordinary = (params.get('recommended') == '' and params.get('profile') == ''
                        and params.get('sort_by') == 'new')
            return dict(count=2 if ordinary or not first else 3, positions=[] if params['start'] >= 2 else
                        [dict(id=101 if first else 102, name='Software Engineer', locations=['India'])])
        with patch.object(sources.Feed, 'json', side_effect=response) as request, \
                patch.object(sources.Feed, 'request', return_value=self.netflix_sitemap(101, 102)):
            rows = sources.fetch('netflix', require_complete=True)
        self.assertEqual([row['external_id'] for row in rows], ['101', '102'])
        self.assertEqual([call.kwargs['params'] for call in request.call_args_list
                          if call.args[0] == '/api/apply/v2/jobs'],
                         [dict(domain='netflix.com', start=start, num=10, recommended='', profile='', sort_by='new')
                          for start in (0, 1, 2, 0)])

    @staticmethod
    def netflix_sitemap(*identifiers):
        return ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                ''.join('<url><loc>https://explore.jobs.netflix.net/careers/job/' + str(identifier) +
                        '-engineer</loc></url>' for identifier in identifiers) + '</urlset>')

    @staticmethod
    def netflix_page(*identifiers, count=2):
        return dict(count=count, positions=[dict(id=identifier, name='Software Engineer', locations=['India'])
                                            for identifier in identifiers])

    @staticmethod
    def netflix_exact_record(identifier=102):
        return {'@type': 'JobPosting', 'title': 'Software Engineer', 'description': '<p>Build software.</p>',
                'url': 'https://explore.jobs.netflix.net/careers/job/' + str(identifier) + '-engineer',
                'hiringOrganization': {'name': 'Netflix'}, 'employmentType': 'FULL_TIME',
                'jobLocation': {'address': {'addressLocality': 'Pune',
                                           'addressCountry': {'@type': 'Country', 'name': 'IN'}}}}

    def netflix_reconciliation(self, pages, statuses, sitemap=None, exact=None):
        pages = iter(pages)
        def response(path, *, params):
            if path.endswith('/open'):
                return {identifier: statuses[identifier] for identifier in params['pids'].split(',')}
            return next(pages)
        def text(path, **kwargs):
            if path.startswith('/careers/sitemap.xml'):
                return self.netflix_sitemap(101, 102) if sitemap is None else sitemap
            return '<script type="application/ld+json">' + json.dumps(
                self.netflix_exact_record() if exact is None else exact) + '</script>'
        with patch.object(sources.Feed, 'json', side_effect=response), \
                patch.object(sources.Feed, 'request', side_effect=text):
            return sources.fetch('netflix', require_complete=True)

    def test_netflix_recovers_the_missing_active_id_after_repeated_pagination(self):
        rows = self.netflix_reconciliation(
            [self.netflix_page(101, count=3), self.netflix_page(101), self.netflix_page(), self.netflix_page(101)],
            {'101': True, '102': True})
        self.assertEqual([row['external_id'] for row in rows], ['101', '102'])
        self.assertEqual(rows[1]['location'], 'Pune, IN')
        self.assertIn('Build software', rows[1]['raw_json']['descriptionHtml'])

    def test_netflix_excludes_only_independently_confirmed_closed_ids(self):
        rows = self.netflix_reconciliation(
            [self.netflix_page(101, 103), self.netflix_page(102), self.netflix_page(), self.netflix_page(101)],
            {'101': True, '102': True, '103': False}, sitemap=self.netflix_sitemap(101, 102, 103))
        self.assertEqual([row['external_id'] for row in rows], ['101', '102'])

    def test_netflix_accepts_official_percent_encoded_title_slugs_but_not_bad_escapes(self):
        sitemap = self.netflix_sitemap(101, 102).replace('-engineer', '-engineer-%E2%80%94-platform')
        record = self.netflix_exact_record()
        record['url'] += '-%E2%80%94-platform'
        rows = self.netflix_reconciliation(
            [self.netflix_page(101), self.netflix_page(), self.netflix_page(101)],
            {'101': True, '102': True}, sitemap=sitemap, exact=record)
        self.assertEqual(len(rows), 2)
        with self.assertRaises(ValueError):
            self.netflix_reconciliation([self.netflix_page(101), self.netflix_page()],
                                        {'101': True, '102': True}, sitemap=sitemap.replace('%E2', '%Q2'))

    def test_netflix_still_rejects_unreconciled_inventory_and_new_first_page_ids(self):
        for final in (self.netflix_page(101, count=3), self.netflix_page(104)):
            with self.subTest(final=final), self.assertRaisesRegex(ValueError, 'disagrees'):
                self.netflix_reconciliation(
                    [self.netflix_page(101, 102), self.netflix_page(), final], {'101': True, '102': True})

    def test_netflix_rejects_bad_sitemaps_and_wrong_host_without_recovery(self):
        for sitemap in ('bad XML', '<urlset/>', self.netflix_sitemap(102).replace('explore.jobs.netflix.net', 'evil.test')):
            with self.subTest(sitemap=sitemap), self.assertRaises(ValueError):
                self.netflix_reconciliation([self.netflix_page(101), self.netflix_page()],
                                            {'101': True, '102': True}, sitemap=sitemap)

    def test_netflix_exact_recovery_requires_identity_employer_description_and_location(self):
        valid = self.netflix_exact_record()
        for change in (dict(url='https://evil.test/careers/job/102'),
                       dict(url='https://explore.jobs.netflix.net/careers/job/999-engineer'),
                       dict(hiringOrganization={'name': 'Other'}), dict(description=''), dict(employmentType=0),
                       dict(jobLocation={'address': {'addressCountry': {'name': None}}})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.netflix_reconciliation([self.netflix_page(101), self.netflix_page()],
                                            {'101': True, '102': True}, exact=dict(valid, **change))

    def test_netflix_requires_exact_boolean_statuses_and_stable_final_status(self):
        for bad in ({'101': True}, {'101': True, '102': 1}):
            pages = iter([self.netflix_page(101, 102), self.netflix_page()])
            def response(path, *, params):
                return bad if path.endswith('/open') else next(pages)
            with self.subTest(bad=bad), patch.object(sources.Feed, 'json', side_effect=response), \
                    patch.object(sources.Feed, 'request', return_value=self.netflix_sitemap(101, 102)):
                with self.assertRaisesRegex(ValueError, 'open-status'):
                    sources.fetch('netflix', require_complete=True)
        pages = iter([self.netflix_page(101, 102), self.netflix_page()])
        statuses = iter([{'101': True, '102': True}, {'101': True, '102': False}])
        def changing(path, *, params):
            return next(statuses) if path.endswith('/open') else next(pages)
        with patch.object(sources.Feed, 'json', side_effect=changing), \
                patch.object(sources.Feed, 'request', return_value=self.netflix_sitemap(101, 102)):
            with self.assertRaisesRegex(ValueError, 'changed during'):
                sources.fetch('netflix', require_complete=True)

    def test_netflix_recovery_and_pagination_are_bounded(self):
        with patch.object(sources, 'NETFLIX_MAX_EXACT_RECOVERIES', 0):
            with self.assertRaisesRegex(ValueError, 'recovery limit'):
                self.netflix_reconciliation([self.netflix_page(101), self.netflix_page()],
                                            {'101': True, '102': True})
        with patch.object(sources, 'MAX_PAGES', 2), \
                patch.object(sources.Feed, 'json', return_value=self.netflix_page(101)) as request:
            with self.assertRaisesRegex(ValueError, 'pagination limit'):
                sources.fetch('netflix', require_complete=True)
        self.assertEqual(request.call_count, 2)

    def test_netflix_status_batches_and_empty_inventory_are_bounded(self):
        feed = MagicMock()
        feed.json.side_effect = lambda path, params: {identifier: True for identifier in params['pids'].split(',')}
        self.assertEqual(len(sources._netflix_open_status(feed, {str(i) for i in range(1, 206)})), 205)
        self.assertEqual([len(call.kwargs['params']['pids'].split(',')) for call in feed.json.call_args_list],
                         [100, 100, 5])
        self.assertEqual(self.netflix_reconciliation(
            [self.netflix_page(count=0), self.netflix_page(count=0)], {}, sitemap=self.netflix_sitemap()), [])

    def test_netflix_conflicting_observations_require_an_exact_official_page(self):
        changed = self.netflix_page(101, 102)
        changed['positions'][0]['name'] = 'Changed Software Engineer'
        rows = self.netflix_reconciliation(
            [self.netflix_page(101), changed, self.netflix_page(), self.netflix_page(101)],
            {'101': True, '102': True}, exact=self.netflix_exact_record(101))
        self.assertIn('descriptionHtml', rows[0]['raw_json'])
        self.assertEqual(rows[0]['title'], 'Software Engineer')

    def test_netflix_reconciliation_stops_between_status_batches_and_closes_session(self):
        for cancelled in (True, False):
            stop, clock = threading.Event(), [0]
            def request(url, data, params, remaining):
                if url.endswith('/open'):
                    if cancelled:
                        stop.set()
                    else:
                        clock[0] = 200
                    return json.dumps({params['pids']: True})
                if '/sitemap.xml' in url:
                    return self.netflix_sitemap(101, 102)
                return json.dumps(self.netflix_page(101, 102) if params['start'] == 0 else self.netflix_page())
            with self.subTest(cancelled=cancelled), patch.object(sources.requests, 'Session') as session, \
                    patch.object(sources.Feed, '_request_once', side_effect=request) as reads, \
                    patch.object(sources, 'NETFLIX_STATUS_BATCH', 1), \
                    patch.object(sources.time, 'monotonic', side_effect=lambda: clock[0]):
                with self.assertRaisesRegex(RuntimeError if cancelled else ValueError,
                                            'stopped' if cancelled else 'time budget'):
                    sources.fetch('netflix', deadline=100, require_complete=True, stop=stop)
            self.assertEqual(reads.call_count, 4)
            session.return_value.close.assert_called_once()

    def test_google_uses_official_date_order_for_every_page(self):
        def page(identifier):
            return ('<span class="SWhIm">2</span> jobs matched'
                    '<li class="lLd3Je"><h3 class="QJPWVe">Software Engineer</h3>'
                    '<a href="jobs/results/' + str(identifier) + '-software-engineer">Details</a></li>')
        with patch.object(sources.Feed, 'request', side_effect=[page(101), page(102)]) as request:
            rows = sources.fetch('google', require_complete=True)
        self.assertEqual([r['external_id'] for r in rows], ['101', '102'])
        self.assertEqual([call.kwargs['params'] for call in request.call_args_list],
                         [dict(page=1, sort_by='date'), dict(page=2, sort_by='date')])

    def test_bofa_unavailable_slots_require_matching_official_sitemap_evidence(self):
        payload = dict(total=3, jobPostings=[dict(bulletFields=['26044027']),
                       dict(title='Analyst', externalPath='/job/India/Analyst_26044028'),
                       dict(bulletFields=['26044029'])])
        root = 'https://ghr.wd1.myworkdayjobs.com/Lateral-US'
        sitemap = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                   ''.join('<url><loc>' + root + path + '</loc></url>' for path in
                           ('null', '/job/India/Analyst_26044028', 'null')) + '</urlset>')
        with patch.object(sources.Feed, 'json', return_value=payload), \
                patch.object(sources.Feed, 'request', return_value=sitemap):
            rows = sources.fetch('bofa', require_complete=True)
        self.assertEqual([r['external_id'] for r in rows], ['26044028'])
        with patch.object(sources.Feed, 'json', return_value=payload), \
                patch.object(sources.Feed, 'request', return_value=sitemap.replace('null', '/job/other')):
            with self.assertRaises(ValueError):
                sources.fetch('bofa', require_complete=True)

    def test_source_reads_retry_transient_interruptions_within_the_deadline(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [b'{}']
        for data in (None, {'searchText': ''}):
            feed = sources.Feed('pwc', 100)
            try:
                with patch.object(feed.session, 'request', side_effect=[requests.ConnectionError('private'), response]) as request, \
                        patch.object(sources.time, 'monotonic', return_value=0), \
                        patch.object(sources.time, 'sleep') as sleep, \
                        self.assertLogs('backend.career_sources', level='WARNING') as logs:
                    self.assertEqual(feed.request('/jobs', data=data), '{}')
                self.assertEqual(request.call_count, 2)
                self.assertEqual(request.call_args.args[0], 'GET' if data is None else 'POST')
                sleep.assert_called_once_with(1)
                self.assertNotIn('private', ' '.join(logs.output))
            finally:
                feed.close()

    def test_source_retries_are_bounded_and_do_not_retry_tls_http_or_expired_budgets(self):
        for error, calls, clock in ((requests.ConnectionError(), 3, None),
                                    (requests.Timeout(), 3, None),
                                    (requests.exceptions.ChunkedEncodingError(), 3, None),
                                    (requests.exceptions.SSLError(), 1, None),
                                    (requests.HTTPError(), 1, None),
                                    (requests.ConnectionError(), 1, [0, 99.5])):
            feed = sources.Feed('pwc', 100)
            try:
                with patch.object(feed.session, 'request', side_effect=error) as request, \
                        patch.object(sources.time, 'monotonic', side_effect=clock, return_value=0), \
                        patch.object(sources.time, 'sleep') as sleep:
                    with self.assertRaises(type(error)):
                        feed.request('/jobs')
                self.assertEqual(request.call_count, calls)
                self.assertEqual(sleep.call_count, calls - 1)
            finally:
                feed.close()

    def test_approved_observations_continue_after_count_changes_without_claiming_complete(self):
        def payload(total, identifier):
            return dict(items=[dict(TotalJobsCount=total, requisitionList=[dict(Id=identifier, Title='Analyst')])])
        pages = [payload(2, '1'), payload(3, '2'), payload(3, '3')]
        coverage = {}
        with patch.object(sources.Feed, 'json', side_effect=pages):
            rows = sources.fetch('jpmorgan', coverage=coverage)
        self.assertEqual([r['external_id'] for r in rows], ['1', '2', '3'])
        self.assertFalse(coverage['complete'])
        with patch.object(sources.Feed, 'json', side_effect=pages):
            with self.assertRaisesRegex(ValueError, 'count changed'):
                sources.fetch('jpmorgan', require_complete=True)

    def test_observed_duplicate_rows_report_incomplete_coverage(self):
        item = dict(title='Analyst', externalPath='/job/India/A_1', locationsText='India')
        coverage = {}
        with patch.object(sources.Feed, 'json', return_value=dict(total=2, jobPostings=[item, item])):
            rows = sources.fetch('hotstar', coverage=coverage)
        self.assertEqual(len(rows), 1)
        self.assertFalse(coverage['complete'])

    def test_oracle_deleted_records_are_not_jobs_and_offsets_use_source_positions(self):
        items = [dict(Id=str(i), Title='Analyst') for i in range(1, 100)]
        items.append(dict(Id='210260948_300015306781955_ORA_DELETED', Title='Removed'))
        pages = [dict(items=[dict(TotalJobsCount=101, requisitionList=items)]),
                 dict(items=[dict(TotalJobsCount=101, requisitionList=[dict(Id='100', Title='Analyst')])])]
        coverage = {}
        with patch.object(sources.Feed, 'json', side_effect=pages) as request:
            rows = sources.fetch('jpmorgan', coverage=coverage)
        self.assertEqual(len(rows), 100)
        self.assertTrue(all(row['external_id'].isdigit() for row in rows))
        self.assertIn('offset=100', request.call_args.kwargs['params']['finder'])
        self.assertFalse(coverage['complete'])
        with patch.object(sources.Feed, 'json', side_effect=pages):
            with self.assertRaisesRegex(ValueError, 'unavailable source records'):
                sources.fetch('jpmorgan', require_complete=True)

    def test_pwc_confirmed_unpublished_slot_advances_source_offset(self):
        first = dict(title='Engineer', externalPath='/job/India/A_1', locationsText='India')
        second = dict(title='Analyst', externalPath='/job/India/B_2', locationsText='India')
        hole = dict(bulletFields=['123456WD'])
        sitemap = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                   '<url><loc>https://pwc.wd3.myworkdayjobs.com/Global_Experienced_Careersnull</loc></url>'
                   '<url><loc>https://pwc.wd3.myworkdayjobs.com/Global_Experienced_Careers/job/India/A_1</loc></url>'
                   '<url><loc>https://pwc.wd3.myworkdayjobs.com/Global_Experienced_Careers/job/India/B_2</loc></url></urlset>')
        pages = [dict(total=3, jobPostings=[first, hole]), dict(total=0, jobPostings=[second])]
        with patch.object(sources.Feed, 'json', side_effect=pages) as request, \
                patch.object(sources.Feed, 'request', return_value=sitemap), \
                self.assertLogs('backend.career_sources', level='WARNING'):
            rows = sources.fetch('pwc', require_complete=True)
        self.assertEqual([r['external_id'] for r in rows], ['1', '2'])
        self.assertEqual([c.kwargs['data']['offset'] for c in request.call_args_list], [0, 2])
        for invalid in ('<broken', '<urlset/>', sitemap.replace('Careersnull', 'Careers/job/other')):
            with patch.object(sources.Feed, 'json', return_value=pages[0]), \
                    patch.object(sources.Feed, 'request', return_value=invalid):
                with self.assertRaises(ValueError):
                    sources.fetch('pwc', require_complete=True)
        with patch.object(sources.Feed, 'json', side_effect=[pages[0], dict(total=3, jobPostings=[])]), \
                patch.object(sources.Feed, 'request', return_value=sitemap):
            with self.assertRaisesRegex(ValueError, 'ended before'):
                sources.fetch('pwc', require_complete=True)
        coverage = {}
        changing = [pages[0], dict(total=4, jobPostings=[second]),
                    dict(total=4, jobPostings=[dict(second, externalPath='/job/India/C_3')])]
        with patch.object(sources.Feed, 'json', side_effect=changing), \
                patch.object(sources.Feed, 'request', return_value=sitemap):
            rows = sources.fetch('pwc', coverage=coverage)
        self.assertEqual([r['external_id'] for r in rows], ['1', '2', '3'])
        self.assertFalse(coverage['complete'])

    def test_automattic_reads_official_embedded_jobs_and_full_descriptions(self):
        item = dict(id=123, type='job', slug='software-engineer', title='Software Engineer',
                    href='https://automattic.com/work-with-us/job/software-engineer/',
                    content='&lt;p&gt;Full engineering requirements.&lt;/p&gt;')
        text = '<script>const ghJobsData = ' + json.dumps([item]) + ';</script>'
        with patch.object(sources.Feed, 'request', return_value=text) as request:
            rows = sources.fetch('automattic', require_complete=True)
        request.assert_called_once_with('/work-with-us/jobs/')
        self.assertEqual(rows[0]['external_id'], '123')
        self.assertEqual(rows[0]['raw_json']['descriptionHtml'], '<p>Full engineering requirements.</p>')
        for items in ([item, item], [dict(item, id=True)], [dict(item, type='other')],
                      [dict(item, href='https://evil.test/job')], [dict(item, content='')], {}):
            with self.subTest(items=items), patch.object(sources.Feed, 'request',
                    return_value='<script>const ghJobsData = ' + json.dumps(items) + ';</script>'):
                with self.assertRaises(ValueError):
                    sources.fetch('automattic', require_complete=True)
        with patch.object(sources.Feed, 'request', return_value='<html>No job data</html>'):
            with self.assertRaises(ValueError):
                sources.fetch('automattic', require_complete=True)

    def test_verified_employer_feeds_return_complete_job_descriptions(self):
        expected = {
            'apryse': ('lever', 'apryse'),
            'twilio': ('greenhouse', 'twilio'),
            'ocrolus': ('greenhouse', 'ocrolusinc'),
            'chainguard': ('greenhouse', 'chainguard'),
            'minio': ('greenhouse', 'minio'),
            'renaissance': ('greenhouse', 'renaissancelearning-nam'),
            'logicgate': ('greenhouse', 'logicgate'),
            'faire': ('greenhouse', 'faire'),
            'cengage': ('workday', 'cengage'),
            'vgs': ('lever', 'verygoodsecurity'),
            'usergems': ('greenhouse', 'usergems'),
            'abnormal': ('abnormal_careers', 'abnormal'),
            'cloudbeds': ('greenhouse', 'cloudbeds'),
            'missionwired': ('lever', 'MissionWired'),
            'patreon': ('ashby', 'patreon'),
            'teikametrics': ('greenhouse', 'teikametrics'),
            'workera': ('greenhouse', 'workera'),
            'valtech': ('greenhouse', 'valtech'),
            'schneidergeospatial': ('lever', 'schneidergis'),
            'protective': ('lever', 'protective'),
            'phdata': ('greenhouse', 'phdata'),
            'upstart': ('greenhouse', 'upstart'),
            'akamai': ('oracle', 'akamai'),
            'awesomemotive': ('workable', 'awesomemotive'),
            'docker': ('ashby', 'docker'),
            'himsandhers': ('ashby', 'hims-and-hers'),
            'constructor': ('ashby', 'constructor'),
            'resilinc': ('lever', 'resilinc'),
            'workiva': ('workday', 'workiva'),
            'kong': ('ashby', 'kong'),
        }
        for key, (kind, slug) in expected.items():
            with self.subTest(key=key):
                self.assertEqual(sources.SOURCES[key][1], kind)
                self.assertEqual(sources.BOARD_SLUGS.get(key, key), slug)
                self.assertIn(key, sources.VERIFIED_WORLDWIDE_SOURCES)
        self.assertEqual(sources.ORACLE['akamai'], 'CX_1')
        self.assertEqual(sources.WORKABLE_ACCOUNTS['awesomemotive'], 'awesomemotive')
        self.assertEqual(sources.WORKDAY['workiva'], ('workiva', 'careers'))

    def test_nielseniq_uses_verified_india_postings_and_full_details(self):
        item = dict(id='123', name='Software Engineer', company={'identifier': 'NielsenIQ'},
                    location={'country': 'in', 'fullLocation': 'Chennai, India'},
                    releasedDate='2026-11-20', typeOfEmployment={'label': 'Full-time'})
        with patch.object(sources.Feed, 'json', return_value={'totalFound': 1, 'content': [item]}) as fetch:
            posting, = sources.fetch('nielseniq')
        self.assertEqual(fetch.call_args.kwargs['params'], dict(country='in', limit=50, offset=0))
        self.assertEqual(posting['url'], 'https://jobs.smartrecruiters.com/NielsenIQ/123')
        posting['raw_json'] = json.dumps(posting['raw_json'])
        detail = dict(item, jobAd={'sections': {'jobDescription': {'text': 'Build software.'},
                                                'qualifications': {'text': 'Know Python.'}}})
        with patch.object(sources.Feed, 'json', return_value=detail):
            prepared = sources.prepare_job(posting)
        self.assertEqual(json.loads(prepared['raw_json'])['descriptionHtml'], 'Build software.<br>Know Python.')
        with patch.object(sources.Feed, 'json', return_value=dict(detail, id='456')):
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                sources.prepare_job(posting)

    def test_whatfix_public_job_link_and_full_description(self):
        page = '<a href="/jobs/fk01234/">Software Engineer\nBengaluru,\nKarnataka,\nIndia\nFull-time</a>'
        with patch.object(sources.Feed, 'request', return_value=page):
            posting, = sources.fetch('whatfix')
        self.assertEqual(posting['location'], 'Bengaluru, Karnataka, India')
        posting['raw_json'] = json.dumps(posting['raw_json'])
        detail = '<div class="js-job-title rb-text-1">Software Engineer</div><div class="jobdesciption"><p>Build software.</p></div>'
        with patch.object(sources.Feed, 'request', return_value=detail):
            prepared = sources.prepare_job(posting)
        self.assertEqual(json.loads(prepared['raw_json'])['descriptionHtml'], '<p>Build software.</p>')

    def test_uscreen_bamboohr_fetches_detail_for_the_same_posting(self):
        item = dict(id='165', jobOpeningName='Customer Growth Manager', atsLocation={'country': 'India'})
        with patch.object(sources.Feed, 'json', return_value={'result': [item]}):
            posting, = sources.fetch('uscreen')
        self.assertEqual(posting['location'], 'India')
        posting['raw_json'] = json.dumps(posting['raw_json'])
        detail = dict(jobOpeningName='Customer Growth Manager', jobOpeningShareUrl=posting['url'], description='Build software.')
        with patch.object(sources.Feed, 'json', return_value={'result': {'jobOpening': detail}}):
            self.assertEqual(json.loads(sources.prepare_job(posting)['raw_json'])['descriptionHtml'], 'Build software.')
            detail['jobOpeningShareUrl'] += '0'
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                sources.prepare_job(posting)

    def google_candidate(self):
        url = 'https://www.google.com/about/careers/applications/jobs/results/90108035430523590-software-engineer/'
        candidate = sources.job('google', '90108035430523590', 'Software Engineer', 'India', url)
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        return candidate

    def test_google_captured_not_found_is_unavailable_not_identity_failure(self):
        from pathlib import Path
        page = (Path(__file__).parent / 'fixtures/google_job_not_found.html').read_text(encoding='utf-8')
        with patch.object(sources.Feed, 'request', return_value=page):
            with self.assertRaises(sources.GoogleJobUnavailable):
                sources.prepare_job(self.google_candidate())
        with patch.object(sources.Feed, 'request', return_value=page.replace('90108035430523590-software', '999-software')):
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                sources.prepare_job(self.google_candidate())

    def test_google_incomplete_cached_or_downloaded_description_is_not_scoreable(self):
        from backend.pipeline_skeleton import extract_job_description
        candidate = self.google_candidate()
        raw = json.loads(candidate['raw_json'])
        raw['descriptionHtml'] = '<p>Software Engineer teaser</p>'
        candidate['raw_json'] = json.dumps(raw)
        with self.assertRaises(sources.CareerDescriptionIncomplete):
            sources.prepare_job(candidate)
        with self.assertRaises(sources.CareerDescriptionIncomplete):
            extract_job_description(candidate)
        empty = '<h3>Minimum qualifications:</h3><h3>About the job</h3><h3>Responsibilities</h3>'
        with self.assertRaises(sources.CareerDescriptionIncomplete):
            sources.validate_google_description(empty)

    def test_google_complete_selected_description_keeps_identity_and_sections(self):
        candidate = self.google_candidate()
        description = '<div class="DkhPwc"><h3>Minimum qualifications:</h3><ul><li>Python experience</li></ul><h3>About the job</h3><p>Build services</p><h3>Responsibilities</h3><p>Deliver services</p></div>'
        page = '<title>Software Engineer — Google Careers</title><link rel="canonical" href="' + candidate['url'] + '">' + description
        with patch.object(sources.Feed, 'request', return_value=page):
            result = sources.prepare_job(candidate)
        self.assertEqual(json.loads(result['raw_json'])['descriptionHtml'], description)

    def test_hsbc_uses_verified_feed_and_pagination(self):
        item = dict(id=123, name='Analyst', locations=['Pune, India'])
        pages = [dict(count=2, positions=[item]),
                 dict(count=2, positions=[dict(item, id=124)])]
        with patch.object(sources.Feed, 'json', side_effect=pages) as request:
            jobs = sources.fetch('hsbc')
        self.assertEqual(len(jobs), 2)
        self.assertEqual(request.call_args.kwargs['params'],
                         dict(domain='hsbc.com', start=1, num=10))
        self.assertEqual(jobs[0]['url'], 'https://portal.careers.hsbc.com/careers/job/123')
        with patch.object(sources.Feed, 'json', return_value=dict(
                count=1, positions=[dict(item, id='../123')])):
            with self.assertRaises(ValueError):
                sources.fetch('hsbc')

    def test_synechron_uses_official_workday_board(self):
        payload=dict(total=1,jobPostings=[dict(title='Python Developer',externalPath='/job/India/Python_JR1',locationsText='Pune, India')])
        with patch.object(sources.Feed,'json',return_value=payload) as request:
            jobs=sources.fetch('synechron')
        self.assertEqual(request.call_args.args[0],'/wday/cxs/synechron/SynechronCareers/jobs')
        self.assertEqual(jobs[0]['url'],'https://synechron.wd1.myworkdayjobs.com/en-US/SynechronCareers/job/India/Python_JR1')

    def test_postman_uses_verified_workday_tenant_and_site(self):
        payload = dict(total=1, jobPostings=[dict(title='Engineer',
                       externalPath='/job/India/Engineer_JR1', locationsText='Bangalore')])
        with patch.object(sources.Feed, 'json', return_value=payload) as request:
            jobs = sources.fetch('postman')
        self.assertEqual(request.call_args.args[0], '/wday/cxs/postman/careers/jobs')
        self.assertEqual(jobs[0]['url'],
                         'https://postman.wd108.myworkdayjobs.com/en-US/careers/job/India/Engineer_JR1')

    def test_workday_403_requires_an_empty_exact_official_search(self):
        candidate = sources.job('postman', 'JR1000052', 'Engineer', 'India',
                                'https://postman.wd108.myworkdayjobs.com/en-US/careers/job/India/Engineer_JR1000052')
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        response = requests.Response()
        response.status_code = 403
        denied = requests.HTTPError(response=response)
        with patch.object(sources.Feed, 'json', side_effect=[denied, dict(total=0, jobPostings=[])]) as request:
            with self.assertRaises(sources.CareerJobUnavailable) as caught:
                sources.prepare_job(candidate)
        self.assertEqual(caught.exception.reason, 'workday_detail_403_search_empty')
        self.assertEqual(request.call_args.kwargs['data']['searchText'], 'JR1000052')
        with patch.object(sources.Feed, 'json', side_effect=[denied, dict(total=1, jobPostings=[{}])]):
            with self.assertRaises(requests.HTTPError):
                sources.prepare_job(candidate)

    def test_jibe_complete_pages_and_description_change_fingerprint(self):
        item = dict(slug='123', title='Analyst', language='en-us',
                    full_location='Pune, India', description='<p>Complete JD</p>',
                    employment_type='FULL_TIME')
        for key in ('cvent', 'zs'):
            pages = [dict(totalCount=2, jobs=[dict(data=item)]),
                     dict(totalCount=2, jobs=[dict(data=dict(item, slug='124'))])]
            with self.subTest(key=key), patch.object(sources.Feed, 'json', side_effect=pages) as request:
                jobs = sources.fetch(key)
            self.assertEqual(len(jobs), 2)
            self.assertEqual(request.call_args.kwargs['params'], dict(page=2, limit=100))
            self.assertNotIn('descriptionHtml', jobs[0]['raw_json'])
            self.assertEqual(jobs[0]['raw_json']['employmentType'], 'FULL_TIME')
            changed = dict(item, description='<p>Changed requirements</p>')
            with patch.object(sources.Feed, 'json', return_value=dict(totalCount=1, jobs=[dict(data=changed)])):
                refreshed = sources.fetch(key)[0]
            self.assertNotEqual(jobs[0]['raw_json']['listing_version'], refreshed['raw_json']['listing_version'])

    def test_jibe_invalid_and_incomplete_snapshots_are_withheld(self):
        item = dict(slug='123', title='Analyst', language='en-us')
        for pages in ([dict(totalCount=2, jobs=[dict(data=item)]), dict(totalCount=2, jobs=[])],
                      [dict(totalCount=2, jobs=[dict(data=item)]), dict(totalCount=2, jobs=[dict(data=item)])],
                      [dict(totalCount=2, jobs=[dict(data=item)]), dict(totalCount=3, jobs=[])],
                      [dict(totalCount=1, jobs=[dict(data=dict(item, slug='../123'))])],
                      [dict(totalCount=1, jobs=[dict(data=dict(item, language='other'))])]):
            with self.subTest(pages=pages), patch.object(sources.Feed, 'json', side_effect=pages):
                if len(pages) > 1:
                    self.assertEqual(len(sources.fetch('cvent')), 1)
                else:
                    with self.assertRaises(ValueError):
                        sources.fetch('cvent')
        with patch.object(sources.Feed, 'json', return_value=dict(totalCount=0, jobs=[])):
            self.assertEqual(sources.fetch('zs'), [])

    def test_jibe_details_preserve_full_description_and_validate_identity(self):
        for key in ('cvent', 'zs'):
            candidate = sources.job(key, '123', 'Analyst', 'Pune, India',
                                    sources.SOURCES[key][2] + '/jobs/123?lang=en-us')
            candidate['raw_json'] = json.dumps(candidate['raw_json'])
            detail = dict(slug='123', language='en-us', title='Analyst',
                          full_location='Pune, India', description='<p>Full JD FINAL REQUIREMENT</p>')
            with self.subTest(key=key), patch.object(sources.Feed, 'json', return_value=detail) as request:
                prepared = sources.prepare_job(candidate)
            self.assertEqual(request.call_args.args[0], '/api/jobs/123/en-us')
            self.assertIn('FINAL REQUIREMENT', json.loads(prepared['raw_json'])['descriptionHtml'])
            for changed in (dict(detail, slug='124'), dict(detail, language='other'),
                            dict(detail, title='Different title'), dict(detail, description='')):
                with patch.object(sources.Feed, 'json', return_value=changed), self.assertRaises(ValueError):
                    sources.prepare_job(candidate)
            with patch.object(sources.Feed, 'json') as request, self.assertRaises(ValueError):
                sources.prepare_job(dict(candidate, url='https://example.test/jobs/123'))
            request.assert_not_called()

    def test_workday_complete_pages_and_stable_metadata(self):
        pages = [dict(total=2, jobPostings=[dict(title='Analyst', externalPath='/job/India/A_1', locationsText='India')]),
                 dict(total=0, jobPostings=[dict(title='Engineer', externalPath='/job/India/B_2', locationsText='India')])]
        with patch.object(sources.Feed, 'json', side_effect=pages) as request:
            jobs = sources.fetch('hotstar')
        self.assertEqual(len(jobs), 2)
        self.assertEqual(request.call_args_list[1].kwargs['data']['offset'], 1)
        self.assertNotIn('descriptionHtml', jobs[0]['raw_json'])
        self.assertEqual(jobs[0]['raw_json']['career_source'], 'hotstar')

    def test_salesforce_rechecks_missing_listings_at_same_offset(self):
        with patch.object(sources.Feed, 'json', side_effect=[{}, dict(total=0, jobPostings=[])]) as request:
            self.assertEqual(sources.fetch('salesforce'), [])
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        with patch.object(sources.Feed, 'json', side_effect=[{}, {}]), self.assertRaises(KeyError):
            sources.fetch('salesforce')

    def test_complete_empty_and_incomplete_duplicate_changed_count(self):
        item = dict(title='Analyst', externalPath='/job/India/A_1', locationsText='India')
        for pages in ([dict(total=2, jobPostings=[item]), dict(total=2, jobPostings=[])],
                      [dict(total=2, jobPostings=[item]), dict(total=2, jobPostings=[item])],
                      [dict(total=2, jobPostings=[item]), dict(total=3, jobPostings=[item])]):
            with self.subTest(pages=pages), patch.object(sources.Feed, 'json', side_effect=pages):
                self.assertEqual(len(sources.fetch('hotstar')), 1)
        with patch.object(sources.Feed, 'json', return_value=dict(total=0, jobPostings=[])):
            self.assertEqual(sources.fetch('hotstar'), [])

    def test_senior_filter_matches_existing_pipeline_rule(self):
        items = [dict(title=title, externalPath='/job/India/A_' + str(index), locationsText='India')
                 for index, title in enumerate(['Analyst', 'Senior Analyst', 'Engineering Manager'])]
        with patch.object(sources.Feed, 'json', return_value=dict(total=3, jobPostings=items)):
            self.assertEqual([job['title'] for job in sources.fetch('bofa')], ['Analyst'])

    def test_oracle_uses_advertised_count_and_known_site(self):
        payload = dict(items=[dict(TotalJobsCount=1, requisitionList=[dict(Id='123', Title='Analyst', PrimaryLocation='India')])])
        with patch.object(sources.Feed, 'json', return_value=payload) as request:
            jobs = sources.fetch('dpworld')
        self.assertIn('siteNumber=CX_1', request.call_args.kwargs['params']['finder'])
        self.assertTrue(jobs[0]['url'].endswith('/CX_1/job/123'))

    def test_idfc_embedded_data_requires_complete_pagination(self):
        item = dict(jobId='P-1', title='Analyst', jobSeqNo='IFBAINP1ENIN', cityStateCountry='India')
        text = 'phApp.ddo = ' + json.dumps(dict(eagerLoadRefineSearch=dict(totalHits=1, data=dict(jobs=[item])))) + ';'
        with patch.object(sources.Feed, 'request', return_value=text):
            self.assertEqual(sources.fetch('idfc')[0]['external_id'], 'P-1')
        with patch.object(sources.Feed, 'request', return_value='<html>Error</html>'):
            with self.assertRaises(ValueError):
                sources.fetch('idfc')

    def test_no_guessed_sources_or_unverified_sources(self):
        for key in ('unknown', 'clutch'):
            with patch.object(sources.requests.Session, 'request') as request:
                with self.assertRaises(ValueError):
                    sources.fetch(key)
                request.assert_not_called()

    def test_idfc_detail_uses_embedded_full_description_and_checks_identity(self):
        candidate = sources.job('idfc', 'P-1', 'DevOps Engineer', 'India',
                                'https://careers.idfcfirst.bank.in/in/en/job/IFBAINP1ENIN/DevOps-Engineer')
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        detail = dict(jobId='P-1', jobSeqNo='IFBAINP1ENIN', title='DevOps Engineer',
                      cityStateCountry='Hyderabad, India', type='Full-Time',
                      description='<p>Complete description FINAL REQUIREMENT</p>',
                      descriptionTeaser='Short teaser')

        def page(job, **changes):
            payload = dict(status=200, hits=1, totalHits=1, data=dict(job=job))
            payload.update(changes)
            return ('<script type="application/ld+json"></script>phApp.ddo = ' +
                    json.dumps(dict(jobDetail=payload)) + ';')

        with patch.object(sources.Feed, 'request', return_value=page(detail)), \
                patch.object(sources.Feed, 'close') as close:
            prepared = sources.prepare_job(candidate)
        close.assert_called_once()
        self.assertEqual(prepared['location'], 'Hyderabad, India')
        self.assertIn('FINAL REQUIREMENT', json.loads(prepared['raw_json'])['descriptionHtml'])
        self.assertEqual(json.loads(prepared['raw_json'])['employmentType'], 'Full-Time')
        invalid_pages = [page(dict(detail, **change)) for change in (
            dict(jobId='P-2'), dict(jobSeqNo='OTHER'), dict(title='Other title'),
            dict(description=''), dict(description=None), dict(description=[]),
            dict(cityStateCountry=[]), dict(type=[]))]
        invalid_pages.extend((page(detail, status=404), page(detail, hits=0), page(detail, hits=True),
                              page(detail, totalHits=2), page(None),
                              '<html>No embedded data</html>', 'phApp.ddo = invalid'))
        for text in invalid_pages:
            with self.subTest(text=text), patch.object(sources.Feed, 'request', return_value=text), \
                    patch.object(sources.Feed, 'close') as close, self.assertRaises(ValueError):
                sources.prepare_job(candidate)
            close.assert_called_once()

    def test_description_host_allowlist_deadline_and_cleanup(self):
        feed = sources.Feed('hotstar', 0)
        self.addCleanup(feed.close)
        with patch.object(feed.session, 'request') as request:
            for path in ('https://example.test/job', '//127.0.0.1/job', '/jobs'):
                with self.assertRaises(ValueError):
                    feed.request(path)
            request.assert_not_called()

    def test_candidate_description_is_full_and_identity_checked(self):
        job = sources.job('hotstar', '1', 'Analyst', 'India',
                          'https://jiostar.wd102.myworkdayjobs.com/en-US/JioStar/job/India/A_1')
        job['raw_json'] = json.dumps(job['raw_json'])
        with patch.object(sources.Feed, 'json', return_value=dict(jobPostingInfo=dict(
                title='Analyst', location='Mumbai', jobDescription='<p>Full description tail</p>'))):
            prepared = sources.prepare_job(job)
        self.assertEqual(prepared['location'], 'Mumbai')
        self.assertIn('Full description tail', json.loads(prepared['raw_json'])['descriptionHtml'])
        with patch.object(sources.Feed, 'json', return_value=dict(jobPostingInfo=dict(
                title='Changed title', jobDescription='<p>Full description</p>'))):
            with self.assertRaises(ValueError):
                sources.prepare_job(job)

    def test_workday_identifier_is_stable_when_title_slug_changes(self):
        identifiers = []
        for path in ('/job/India/Analyst_JR1', '/job/India/Analyst-New_JR1'):
            payload = dict(total=1, jobPostings=[dict(title='Analyst', externalPath=path, locationsText='2 Locations')])
            with patch.object(sources.Feed, 'json', return_value=payload):
                result = sources.fetch('hotstar')[0]
            identifiers.append(result['external_id'])
            self.assertIsNone(result['location'])
        self.assertEqual(identifiers, ['JR1', 'JR1'])

    def test_pwc_denied_detail_requires_independent_empty_search_before_retiring(self):
        import requests
        candidate = sources.job('pwc', '123WD-3', 'Analyst', 'India',
                                sources.SOURCES['pwc'][2] + '/en-US/Global_Experienced_Careers/job/India/A_123WD-3')
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        response = requests.Response()
        response.status_code = 403
        denied = requests.HTTPError(response=response)
        with patch.object(sources.Feed, 'json', side_effect=[denied, dict(total=0, jobPostings=[])]) as request:
            with self.assertRaises(sources.CareerJobUnavailable):
                sources.prepare_job(candidate)
        self.assertEqual(request.call_args.kwargs['data']['searchText'], '123WD')
        for search in (dict(total=1, jobPostings=[{}]), dict(total=False, jobPostings=[]),
                       dict(total=0), dict(total=0, jobPostings=[{}])):
            with self.subTest(search=search), patch.object(sources.Feed, 'json', side_effect=[denied, search]):
                with self.assertRaises(requests.HTTPError):
                    sources.prepare_job(candidate)
        for failure in (requests.Timeout(), requests.ConnectionError()):
            with patch.object(sources.Feed, 'json', side_effect=[denied, failure]):
                with self.assertRaises(type(failure)):
                    sources.prepare_job(candidate)
        response.status_code = 429
        with patch.object(sources.Feed, 'json', side_effect=denied) as request:
            with self.assertRaises(requests.HTTPError):
                sources.prepare_job(candidate)
        request.assert_called_once()

    def test_structured_job_requires_description_not_listing_summary(self):
        html = '<script type="application/ld+json">' + json.dumps(dict(
            **{'@type': 'JobPosting'}, title='Analyst', description='<p>Requirements</p>')) + '</script>'
        self.assertEqual(sources.structured_job(html)['title'], 'Analyst')
        with self.assertRaises(ValueError):
            sources.structured_job('<html>No structured job</html>')

    def test_sap_description_preserves_tail_and_self_closing_tags(self):
        for html in ('<span class="jobdescription"><p>Python<br/>SQL &amp; tail</p></span>',
                     '<span class="joblayouttoken-label">Job Description: </span><span class="rtltextaligneligible"><p>Python<br/>SQL &amp; tail</p></span>'):
            description = ''.join(sources.Description(html).parts)
            self.assertIn('SQL &amp; tail', description)
            self.assertIn('<br/>', description)

    def test_sap_and_nomura_complete_listings(self):
        payload = dict(totalJobs=1, jobSearchResult=[dict(response=dict(
            id='1', unifiedStandardTitle='Analyst', jobLocationShort=['Mumbai<br/>']))])
        with patch.object(sources.Feed, 'json', return_value=payload) as request:
            self.assertEqual(sources.fetch('wipro')[0]['location'], 'Mumbai')
            self.assertEqual(request.call_args.kwargs['data']['sortBy'], 'date')
        html = 'Results 1 to 1 of 1<tr class="data-row"><td><a class="jobTitle-link" href="/Nomura/job/Analyst/1/">Analyst</a><span class="jobLocation">Mumbai, IN</span></td></tr>'
        with patch.object(sources.Feed, 'request', return_value=html):
            self.assertEqual(sources.fetch('nomura')[0]['location'], 'Mumbai, IN')

    def test_oracle_requires_full_description_and_identity(self):
        candidate = sources.job('dpworld', '1', 'Analyst', 'India',
                                 'https://ehpv.fa.em2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1')
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        payload = dict(items=[dict(Id='1', Title='Analyst', ExternalDescriptionStr='<p>Full JD</p>',
                                  ExternalQualificationsStr='<p>Python</p>')])
        with patch.object(sources.Feed, 'json', return_value=payload) as request:
            result = sources.prepare_job(candidate)
        self.assertIn('recruitingCEJobRequisitionDetails', request.call_args.args[0])
        self.assertIn('Python', json.loads(result['raw_json'])['descriptionHtml'])
        payload['items'][0].pop('ExternalDescriptionStr')
        with patch.object(sources.Feed, 'json', return_value=payload), self.assertRaises(ValueError):
            sources.prepare_job(candidate)

    def test_barclays_excludes_recommended_jobs_outside_results(self):
        html = '<div data-total-job-results="1"></div><div id="search-results-list"><a href="/job/analyst/1" data-job-id="1"><strong>Analyst</strong></a></div><a href="/job/recommended/2" data-job-id="2">Other Analyst</a>'
        with patch.object(sources.Feed, 'request', return_value=html):
            self.assertEqual([job['external_id'] for job in sources.fetch('barclays')], ['1'])

    def test_invalid_stored_data_and_missing_career_metadata_fail_without_network(self):
        from backend import pipeline_skeleton
        for raw in ('[]', 'null', '{"career_source": []}'):
            with self.assertRaises(ValueError):
                sources.prepare_job(dict(raw_json=raw))
        with patch.object(pipeline_skeleton.requests, 'get') as request:
            with self.assertRaises(ValueError):
                pipeline_skeleton.fetch_jobs_for_company(dict(ats_type='greenhouse', board_slug='career-site-wipro'))
            request.assert_not_called()
