"""Offline fixtures for the verified public enterprise career formats."""

import base64
import json
import unittest
from unittest.mock import patch
from urllib.parse import quote

import requests

from backend import career_sources as sources


def icici_client():
    """Synthetic public client: no employer keys or downloaded source in fixtures."""
    values = ['unused'] * 1799
    rotation = 412
    fields = {index: '0' for index in (0xed, 0x2f3, 0x29f, 0x102, 0x1c4, 0x6b1, 0x513, 0x543, 0x61d, 0x4c1)}
    fields.update({0x29f: str(0x38892 * 3), 0x713: 'AES-GCM', 0x27f: 'Career/getFeaturedJobs/1',
                   0x665: 'Career/getSingleJob/1/', 0x144: bytes(range(32)).hex(), 0x50b: 'public-v1:'})
    for index, value in fields.items():
        values[(index - 0x9c + rotation) % len(values)] = value
    alphabet = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+/='
    translation = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/', alphabet[:64])
    encoded = [base64.b64encode(value.encode()).decode().rstrip('=').translate(translation) for value in values]
    return ("function a104_0x35d0(){const _0x2baaa7=[" + ','.join("'" + value + "'" for value in encoded)
            + "];const _0x1f0463='" + alphabet + "';}")


def icici_response(rows, count=None):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    # Fixed nonce/key are exclusively synthetic deterministic test data.
    nonce = bytes(range(12))
    ciphertext = AESGCM(bytes(range(32))).encrypt(nonce, json.dumps(rows).encode(), None)
    result = dict(ResponseCode=100, Data='public-v1:' + base64.b64encode(nonce + ciphertext).decode())
    if count is not None:
        result['No Of Records'] = count
    return result


def apple_page(section, data):
    if section == 'search':
        data = dict(data, filters=dict(locations=[dict(id='postLocation-INDC')]))
    payload = dict(loaderData={section: data}, errors=None)
    return '<script>window.__staticRouterHydrationData = JSON.parse(' + json.dumps(json.dumps(payload)) + ');</script>'


def google_card(identifier='123', title='Engineer', full=False):
    return ('<li class="lLd3Je"><h3 class="Ki3IFe">' + title + '</h3>'
            '<span class="r0wTof ">Bengaluru, India</span>'
            '<a href="jobs/results/' + identifier + '-engineer">Learn more</a>'
            '<h3>Minimum qualifications:</h3><ul><li>Python &amp; SQL</li></ul>' +
            ('<h3>About the job</h3><p>Build systems</p><h3>Responsibilities</h3><ul><li>FINAL REQUIREMENT</li></ul>' if full else '') + '</li>')


def google_detail(identifier='123', title='Engineer', full=True):
    return ('<title>' + title + ' — Google Careers</title><link rel="canonical" '
            'href="https://www.google.com/about/careers/applications/jobs/results/' + identifier + '-engineer">' +
            google_card('999', title='Unrelated search result') + '<div class="DkhPwc ">' +
            '<h3>Minimum qualifications:</h3><ul><li>Python &amp; SQL</li></ul>' +
            ('<h3>About the job</h3><p>Build systems</p><h3>Responsibilities</h3><ul><li>FINAL REQUIREMENT</li></ul>' if full else '') + '</div>')


class MajorCompanySourceTests(unittest.TestCase):
    def candidate(self, key, identifier, url):
        result = sources.job(key, identifier, 'Engineer', 'India', url)
        result['raw_json'] = json.dumps(result['raw_json'])
        return result

    def test_pwc_reuses_verified_workday_protocol(self):
        payload = dict(total=1, jobPostings=[dict(title='Engineer', externalPath='/job/India/Engineer_123WD', locationsText='India')])
        with patch.object(sources.Feed, 'json', return_value=payload) as request:
            jobs = sources.fetch('pwc')
        self.assertEqual(request.call_args.args[0], '/wday/cxs/pwc/Global_Experienced_Careers/jobs')
        self.assertEqual(jobs[0]['external_id'], '123WD')

    def test_pwc_malformed_page_retains_prior_observations_with_warning(self):
        pages = [dict(total=2, jobPostings=[dict(title='Engineer', externalPath='/job/India/Engineer_123WD')]),
                 dict(total=0, jobPostings=[dict(bulletFields=['124WD'])])]
        with patch.object(sources.Feed, 'json', side_effect=pages), \
                patch.object(sources.Feed, 'request', return_value='<urlset/>') as sitemap, \
                patch.object(sources.Feed, 'close') as close, \
                self.assertLogs('backend.career_sources', level='WARNING') as logs:
            jobs = sources.fetch('pwc')
        self.assertEqual([item['external_id'] for item in jobs], ['123WD'])
        self.assertIn('Incomplete observations retained: source=pwc rows=1 error=ValueError', ' '.join(logs.output))
        self.assertIn('reason=validation_failed page=2 expected=2 advertised=0', ' '.join(logs.output))
        self.assertIn('location=_listings:', ' '.join(logs.output))
        sitemap.assert_called_once_with('/Global_Experienced_Careers/siteMap.xml')
        close.assert_called_once()

    def test_google_partial_diagnostics_distinguish_count_parsing_and_deadline(self):
        first = '<span class="SWhIm">2</span> jobs matched' + google_card()
        cases = [
            ('<span class="SWhIm">3</span> jobs matched' + google_card('124'),
             'listing_count_changed_or_invalid_items', 'advertised=3 batch_rows=1'),
            ('<html>Unavailable</html>', 'google_count_missing', 'advertised=None batch_rows=None'),
            (ValueError('Career feed time budget exhausted; snapshot withheld'),
             'deadline_exhausted', 'advertised=None batch_rows=None'),
            (requests.Timeout('private-response-token'), 'request_failed', 'http_status=unavailable'),
            (ValueError('private-response-token'), 'validation_failed', 'http_status=unavailable'),
        ]
        for second, reason, detail in cases:
            with self.subTest(reason=reason), patch.object(sources.Feed, 'request', side_effect=[first, second]), \
                    patch.object(sources.Feed, 'close') as close, \
                    self.assertLogs('backend.career_sources', level='WARNING') as logs:
                jobs = sources.fetch('google')
            self.assertEqual(len(jobs), 1)
            output = ' '.join(logs.output)
            self.assertIn('reason=' + reason + ' page=2 expected=2', output)
            self.assertIn(detail, output)
            self.assertNotIn('private-response-token', output)
            close.assert_called_once()

    def test_google_paginates_and_preserves_complete_nested_description(self):
        compact = google_card().replace('Ki3IFe', 'QJPWVe').replace('123-engineer"', '123-engineer?page=1"')
        pages = ['<span class="SWhIm">2</span> jobs matched' + compact,
                 '<span class="SWhIm">2</span> jobs matched' + google_card('124')]
        with patch.object(sources.Feed, 'request', side_effect=pages) as request:
            jobs = sources.fetch('google')
        self.assertEqual(len(jobs), 2)
        self.assertEqual(request.call_args.kwargs['params'], dict(page=2, sort_by='date'))
        candidate = self.candidate('google', '123', jobs[0]['url'])
        candidate['location'] = 'Bengaluru, India'
        with patch.object(sources.Feed, 'request', return_value=google_detail()):
            prepared = sources.prepare_job(candidate)
        self.assertIn('FINAL REQUIREMENT', json.loads(prepared['raw_json'])['descriptionHtml'])
        self.assertEqual(prepared['location'], 'Bengaluru, India')
        for html in (google_detail(full=False), google_detail('124'), google_detail(title='Other')):
            with self.subTest(html=html), patch.object(sources.Feed, 'request', return_value=html):
                with self.assertRaises(ValueError):
                    sources.prepare_job(candidate)
        for html in ('<html>Unavailable</html>', '<li class="lLd3Je"><p>Truncated'):
            with patch.object(sources.Feed, 'request', return_value=html), self.assertRaises(ValueError):
                sources.fetch('google')

    def test_apple_india_pagination_and_full_description_sections(self):
        item = dict(reqId='123-456', transformedPostingTitle='engineer', postingTitle='Engineer',
                    locations=[dict(city='Bengaluru', countryName='India')])
        pages = [apple_page('search', dict(totalRecords=2, searchResults=[item])),
                 apple_page('search', dict(totalRecords=2, searchResults=[dict(item, reqId='124-456')]))]
        with patch.object(sources.Feed, 'request', side_effect=pages) as request:
            jobs = sources.fetch('apple')
        self.assertEqual(request.call_args.kwargs['params'], dict(location='india-INDC', page=2))
        candidate = self.candidate('apple', '123-456', jobs[0]['url'])
        detail = dict(item, jobSummary='Summary', description='Full job', minimumQualifications='Python',
                      preferredQualifications='FINAL REQUIREMENT', jobType='RETAIL')
        with patch.object(sources.Feed, 'request', return_value=apple_page('jobDetails', dict(jobsData=detail))):
            prepared = sources.prepare_job(candidate)
        raw = json.loads(prepared['raw_json'])
        self.assertEqual(raw['descriptionHtml'], 'Summary\nFull job\nPython\nFINAL REQUIREMENT')
        self.assertNotIn('employmentType', raw)
        for changed in (dict(detail, reqId='different'), dict(detail, postingTitle='Changed'), dict(detail, description='')):
            with patch.object(sources.Feed, 'request', return_value=apple_page('jobDetails', dict(jobsData=changed))):
                with self.assertRaises(ValueError):
                    sources.prepare_job(candidate)
        for html in ('<html>No data</html>', 'window.__staticRouterHydrationData = JSON.parse(123)'):
            with self.assertRaises(ValueError):
                sources.apple_data(html, 'search')
        with patch.object(sources.Feed, 'request', return_value=apple_page('search', dict(totalRecords=1, searchResults=[dict(item, reqId='../123')]))):
            with self.assertRaises(ValueError):
                sources.fetch('apple')

    def test_apple_pipeline_uses_canonical_url_without_following_redirects(self):
        item = dict(reqId='PIPE-123', transformedPostingTitle='engineer', postingTitle='Engineer',
                    locations=[dict(countryName='India')])
        with patch.object(sources.Feed, 'request', return_value=apple_page('search', dict(totalRecords=1, searchResults=[item]))):
            candidate = sources.fetch('apple')[0]
        self.assertEqual(candidate['url'], 'https://jobs.apple.com/en-us/details/123/engineer')
        candidate['raw_json'] = json.dumps(candidate['raw_json'])
        detail = dict(item, description='Full job', minimumQualifications='Python')
        with patch.object(sources.Feed, 'request', return_value=apple_page('jobDetails', dict(jobsData=detail))) as request:
            sources.prepare_job(candidate)
        self.assertEqual(request.call_args.args[0], candidate['url'])

    def test_apple_rejects_ignored_country_filter_and_invalid_location_values(self):
        text = apple_page('search', dict(totalRecords=0, searchResults=[])).replace('postLocation-INDC', 'postLocation-USA')
        with patch.object(sources.Feed, 'request', return_value=text), self.assertRaises(ValueError):
            sources.fetch('apple')
        for places in ('India', [None], [dict(city=123)], [dict(countryName=['India'])]):
            with self.subTest(places=places), self.assertRaises(ValueError):
                sources.apple_location(dict(locations=places))

    def test_amazon_retains_full_qualifications_and_filters_india(self):
        item = dict(id_icims='123', job_path='/en/jobs/123/engineer', country_code='IND', title='Engineer',
                    description='Full JD', basic_qualifications='Python', preferred_qualifications='FINAL REQUIREMENT',
                    location='Bengaluru, India', job_schedule_type='full-time')
        with patch.object(sources.Feed, 'json', return_value=dict(hits=1, jobs=[item])) as request:
            jobs = sources.fetch('amazon')
        self.assertEqual(request.call_args.kwargs['params']['normalized_country_code[]'], 'IND')
        raw = jobs[0]['raw_json']
        self.assertIn('Python', raw['descriptionHtml'])
        self.assertIn('FINAL REQUIREMENT', raw['descriptionHtml'])
        for changed in (dict(item, country_code='USA'), dict(item, job_path='/en/jobs/456/other'),
                        dict(item, description=''), dict(item, basic_qualifications=None)):
            with patch.object(sources.Feed, 'json', return_value=dict(hits=1, jobs=[changed])):
                with self.assertRaises(ValueError):
                    sources.fetch('amazon')
        with patch.object(sources.Feed, 'json', return_value=dict(error='unavailable', hits=0, jobs=[])):
            with self.assertRaises(ValueError):
                sources.fetch('amazon')

    def test_amazon_accepts_sf_identifiers_and_validates_their_urls(self):
        item = dict(id_icims='SF260123206',
                    job_path='/en/jobs/SF260123206/customer-service-associate-delhi-india',
                    country_code='IND', title='Customer Service Associate', location='Delhi, India',
                    description='Full job description', basic_qualifications='Required qualifications')
        with patch.object(sources.Feed, 'json', return_value=dict(hits=1, jobs=[item])):
            jobs = sources.fetch('amazon')
        self.assertEqual(jobs[0]['external_id'], 'SF260123206')
        self.assertEqual(jobs[0]['url'], 'https://www.amazon.jobs' + item['job_path'])
        for identifier in ('SF', 'SF123/456', 'SF１２３', '../123', '', 123):
            with self.subTest(identifier=identifier), patch.object(
                    sources.Feed, 'json', return_value=dict(hits=1, jobs=[dict(
                        item, id_icims=identifier, job_path='/en/jobs/' + str(identifier) + '/engineer')])):
                with self.assertRaises(ValueError):
                    sources.fetch('amazon')
        for changed in (dict(item, job_path='/en/jobs/SF999/engineer'), dict(item, country_code='USA'),
                        dict(item, description=''), dict(item, basic_qualifications=None)):
            with self.subTest(changed=changed), patch.object(
                    sources.Feed, 'json', return_value=dict(hits=1, jobs=[changed])):
                with self.assertRaises(ValueError):
                    sources.fetch('amazon')

    def test_netflix_pagination_and_invalid_locations(self):
        item = dict(id=123, name='Engineer', locations=['Mumbai,India'], t_update=100)
        pages = iter([dict(count=2, positions=[item]), dict(count=2, positions=[dict(item, id=124)]),
                      dict(count=2, positions=[]), dict(count=2, positions=[item])])
        sitemap = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                   ''.join('<url><loc>https://explore.jobs.netflix.net/careers/job/' + str(identifier) +
                           '-engineer</loc></url>' for identifier in (123, 124)) + '</urlset>')
        def response(path, *, params):
            return {'123': True, '124': True} if path.endswith('/open') else next(pages)
        with patch.object(sources.Feed, 'json', side_effect=response) as request, \
                patch.object(sources.Feed, 'request', return_value=sitemap):
            jobs = sources.fetch('netflix')
        self.assertEqual(request.call_args.kwargs['params'],
                         dict(domain='netflix.com', start=0, num=10, recommended='', profile='', sort_by='new'))
        self.assertEqual(jobs[0]['url'], 'https://explore.jobs.netflix.net/careers/job/123')
        for changed in (dict(item, id='../123'), dict(item, locations='India'), dict(item, department={}),
                        dict(item, id=10**20)):
            with patch.object(sources.Feed, 'json', return_value=dict(count=1, positions=[changed])):
                with self.assertRaises(ValueError):
                    sources.fetch('netflix')

    def test_microsoft_search_pagination_and_full_description(self):
        item = dict(id=123, positionUrl='/careers/job/123', name='Engineer',
                    locations=['Bengaluru, India'], postedTs=1234, department='Engineering')
        def payload(items):
            return dict(status=200, error=dict(message='', body=''), data=dict(count=2, positions=items))
        pages = [payload([item]), payload([dict(item, id=124, positionUrl='/careers/job/124')])]
        with patch.object(sources.Feed, 'json', side_effect=pages) as request:
            jobs = sources.fetch('microsoft')
        self.assertEqual([row['external_id'] for row in jobs], ['123', '124'])
        self.assertEqual(request.call_args.args[0], '/api/pcsx/search')
        self.assertEqual(request.call_args.kwargs['params']['start'], 1)
        candidate = self.candidate('microsoft', '123', jobs[0]['url'])
        candidate['location'] = jobs[0]['location']
        detail = dict(title='Engineer', url=jobs[0]['url'], description='<p>Full requirements tail</p>',
                      employmentType='FULL_TIME', **{'@type': 'JobPosting'})
        def html(value):
            return '<script type="application/ld+json">' + json.dumps(value) + '</script>'
        with patch.object(sources.Feed, 'request', return_value=html(detail)):
            prepared = sources.prepare_job(candidate)
        self.assertIn('Full requirements tail', json.loads(prepared['raw_json'])['descriptionHtml'])
        self.assertEqual(prepared['location'], 'Bengaluru, India')
        self.assertEqual(json.loads(prepared['raw_json'])['employmentType'], 'FULL_TIME')
        for changed in (dict(detail, url='https://example.test/wrong'), dict(detail, title='Other'),
                        dict(detail, description='')):
            with self.subTest(detail=changed), patch.object(sources.Feed, 'request', return_value=html(changed)):
                with self.assertRaises(ValueError):
                    sources.prepare_job(candidate)
        for changed in (dict(item, id=True), dict(item, positionUrl='/careers/job/999'),
                        dict(item, locations=['India', None])):
            with self.subTest(item=changed), patch.object(sources.Feed, 'json', return_value=payload([changed])):
                with self.assertRaises(ValueError):
                    sources.fetch('microsoft')
        with patch.object(sources.Feed, 'json', return_value=dict(status=429, error='limited')):
            with self.assertRaises(ValueError):
                sources.fetch('microsoft')
        with patch.object(sources.Feed, 'json', return_value=dict(status=200, error=dict(message='', body=''),
                                                                  data=dict(count=0, positions=[]))):
            self.assertEqual(sources.fetch('microsoft'), [])

    def test_circle_reuses_phenom_pagination_and_full_description_validation(self):
        item = dict(jobId='JR1', title='Analyst', jobSeqNo='CIICIRUSJR1EXTERNALENUS',
                    cityStateCountry='London, United Kingdom')
        other = dict(item, jobId='JR2', jobSeqNo='CIICIRUSJR2EXTERNALENUS')
        pages = ['phApp.ddo = ' + json.dumps(dict(eagerLoadRefineSearch=dict(totalHits=2, data=dict(jobs=rows))))
                 for rows in ([item], [other])]
        with patch.object(sources.Feed, 'request', side_effect=pages) as request:
            jobs = sources.fetch('circle', require_complete=True)
        self.assertEqual([row['external_id'] for row in jobs], ['JR1', 'JR2'])
        self.assertEqual(request.call_args.args[0], '/us/en/search-results')
        self.assertEqual(request.call_args.kwargs['params']['from'], 1)
        self.assertEqual(jobs[0]['url'], 'https://careers.circle.com/us/en/job/CIICIRUSJR1EXTERNALENUS/Analyst')
        candidate = dict(jobs[0], raw_json=json.dumps(jobs[0]['raw_json']))
        posting = dict(item, description='<p>Full Circle description FINAL REQUIREMENT</p>', type='Full time')
        def detail(changed):
            return 'phApp.ddo = ' + json.dumps(dict(jobDetail=dict(status=200, hits=1, totalHits=1,
                                                                  data=dict(job=changed))))
        with patch.object(sources.Feed, 'request', return_value=detail(posting)):
            result = sources.prepare_job(candidate)
        self.assertIn('FINAL REQUIREMENT', json.loads(result['raw_json'])['descriptionHtml'])
        for changed in (dict(posting, jobId='JR2'), dict(posting, jobSeqNo='OTHER'),
                        dict(posting, description=''), dict(posting, title='Other role')):
            with self.subTest(changed=changed), patch.object(sources.Feed, 'request', return_value=detail(changed)):
                with self.assertRaises(ValueError):
                    sources.prepare_job(candidate)
        with patch.object(sources.Feed, 'request', return_value='<html>Unavailable</html>'):
            with self.assertRaises(ValueError):
                sources.fetch('circle', require_complete=True)

    def test_microsoft_is_enabled_for_validated_additive_observations(self):
        from backend.job_ingestion import mode_for_source
        self.assertNotIn('microsoft', sources.UNVERIFIED_SOURCES)
        self.assertIn('microsoft', sources.VERIFIED_WORLDWIDE_SOURCES)
        self.assertEqual(mode_for_source('microsoft'), 'observed')
        item = dict(id=123, positionUrl='/careers/job/123', name='Engineer', locations=['India'])
        first = dict(status=200, error=dict(message='', body=''), data=dict(count=2, positions=[item]))
        response = requests.Response()
        response.status_code = 429
        error = requests.HTTPError(response=response)
        coverage = {}
        with patch.object(sources.Feed, 'json', side_effect=[first, error]), \
                self.assertLogs('backend.career_sources', level='WARNING'):
            jobs = sources.fetch('microsoft', coverage=coverage)
        self.assertEqual([row['external_id'] for row in jobs], ['123'])
        self.assertFalse(coverage['complete'])
        with patch.object(sources.Feed, 'json', side_effect=[first, error]):
            with self.assertRaises(requests.HTTPError):
                sources.fetch('microsoft', require_complete=True)

    def test_microsoft_recovery_preserves_incomplete_coverage_and_uses_observations(self):
        import time
        import threading
        from scripts import fetch_recovery
        company = dict(id=17, career_source='microsoft', fingerprint='a' * 64)
        def observed(*args, **kwargs):
            kwargs['coverage']['complete'] = False
            return [sources.job('microsoft', '123', 'Engineer', 'India',
                                'https://apply.careers.microsoft.com/careers/job/123')]
        with patch.object(sources, 'fetch', side_effect=observed) as fetch:
            payload = json.loads(fetch_recovery.prepare(company, time.monotonic() + 300, threading.Event()))
        self.assertNotIn('require_complete', fetch.call_args.kwargs)
        self.assertEqual(payload['endpoint'], 'observations')
        self.assertFalse(payload['complete'])
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['batches'][0]['mode'], 'observed')

    def test_meta_official_sitemap_preserves_full_sections_and_posting_identity(self):
        from backend.job_ingestion import mode_for_source
        url = 'https://www.metacareers.com/profile/job_details/123/'
        sitemap = '<urlset><url><loc>' + url + '</loc></url></urlset>'
        posting = dict(**{'@type': 'JobPosting'}, title='Software Engineer',
                       identifier=dict(name='Meta', value='a1KExample'), hiringOrganization=dict(name='Meta'),
                       description='<p>Overview</p>', responsibilities='<p>RESPONSIBILITY TAIL</p>',
                       qualifications='<p>QUALIFICATION TAIL</p>', employmentType='FULL_TIME',
                       jobLocation=[dict(address=dict(addressLocality='London', addressCountry='UK'))],
                       jobLocationType='TELECOMMUTE')
        def detail(value, canonical=url):
            return ('<link rel="canonical" href="' + canonical + '">' +
                    '<script type="application/ld+json">' + json.dumps(value) + '</script>')
        with patch.object(sources.Feed, 'request', side_effect=[sitemap, detail(posting)]) as request:
            jobs = sources.fetch('meta', require_complete=True)
        self.assertEqual(mode_for_source('meta'), 'observed')
        self.assertEqual(request.call_args_list[0].args[0], '/jobsearch/sitemap.xml')
        self.assertEqual(jobs[0]['external_id'], '123')
        self.assertEqual(jobs[0]['location'], 'Remote; London, UK')
        coverage={}
        other=url.replace('/123/','/456/')
        two=sitemap.replace('</urlset>','<url><loc>'+other+'</loc></url></urlset>')
        def response(path):
            if path=='/jobsearch/sitemap.xml':
                return two
            return detail(posting,canonical=other) if path==other else '<html>Job not found</html>'
        with patch.object(sources.Feed,'request',side_effect=response):
            remaining=sources.fetch('meta',coverage=coverage)
        self.assertEqual([row['external_id'] for row in remaining],['456'])
        with patch.object(sources.time, 'monotonic', return_value=10), \
                patch.object(sources.Feed, 'request', side_effect=response) as read:
            with self.assertRaisesRegex(ValueError, 'No valid Meta job observations'):
                sources.fetch('meta', deadline=10.5, coverage={})
            read.assert_called_once_with('/jobsearch/sitemap.xml')
        self.assertFalse(coverage['complete'])
        raw = jobs[0]['raw_json']
        self.assertIn('RESPONSIBILITY TAIL', raw['descriptionHtml'])
        self.assertIn('QUALIFICATION TAIL', raw['descriptionHtml'])
        for changed in (dict(posting, responsibilities=''), dict(posting, qualifications=None),
                        dict(posting, hiringOrganization=dict(name='Other')),
                        dict(posting, identifier=dict(name='Other', value='123')),
                        dict(posting, jobLocation=[dict(address=dict(addressCountry=[]))])):
            with self.subTest(changed=changed), patch.object(sources.Feed, 'request', side_effect=[sitemap, detail(changed)]):
                with self.assertRaises(ValueError):
                    sources.fetch('meta', require_complete=True)
        for page in (detail(posting, canonical='https://example.test/123/'), '<html>Job not found</html>'):
            with patch.object(sources.Feed, 'request', side_effect=[sitemap, page]):
                with self.assertRaises(ValueError):
                    sources.fetch('meta', require_complete=True)
        for invalid in ('<not-xml', '<wrong/>', '<urlset><url><loc>https://example.test/123/</loc></url></urlset>'):
            with patch.object(sources.Feed, 'request', return_value=invalid):
                with self.assertRaises(ValueError):
                    sources.fetch('meta', require_complete=True)
        second = 'https://www.metacareers.com/profile/job_details/124/'
        two = '<urlset><url><loc>' + url + '</loc></url><url><loc>' + second + '</loc></url></urlset>'
        coverage = {}
        with patch.object(sources.Feed, 'request', side_effect=[two, detail(posting), requests.Timeout()]), \
                self.assertLogs('backend.career_sources', level='WARNING'):
            jobs = sources.fetch('meta', coverage=coverage)
        self.assertEqual([row['external_id'] for row in jobs], ['123'])
        self.assertFalse(coverage['complete'])

    def test_paradox_uses_official_workday_search_and_requires_paradox_description(self):
        self.assertEqual(sources.WORKDAY['paradox'], ('workday', 'Workday'))
        item = dict(title='Software Engineer', externalPath='/job/India/Software-Engineer_JR-123', locationsText='India')
        with patch.object(sources.Feed, 'json', return_value=dict(total=1, jobPostings=[item])) as request:
            jobs = sources.fetch('paradox', require_complete=True)
        self.assertEqual(request.call_args.args[0], '/wday/cxs/workday/Workday/jobs')
        self.assertEqual(request.call_args.kwargs['data']['searchText'], 'Paradox')
        self.assertEqual(jobs[0]['url'], 'https://workday.wd5.myworkdayjobs.com/en-US/Workday' + item['externalPath'])
        candidate = dict(jobs[0], raw_json=json.dumps(jobs[0]['raw_json']))
        detail = dict(title='Software Engineer', jobDescription='<p>Join the Paradox team. FINAL REQUIREMENT</p>', location='India')
        with patch.object(sources.Feed, 'json', return_value=dict(jobPostingInfo=detail)):
            prepared = sources.prepare_job(candidate)
        self.assertIn('FINAL REQUIREMENT', json.loads(prepared['raw_json'])['descriptionHtml'])
        for description in ('<p>Unrelated Workday team</p>', None):
            with patch.object(sources.Feed, 'json', return_value=dict(jobPostingInfo=dict(detail, jobDescription=description))):
                with self.assertRaises(ValueError):
                    sources.prepare_job(candidate)

    def test_futures_first_requires_complete_listing_and_full_description(self):
        payload = dict(meta=dict(total_jobs=1, pagination=dict(current_page=1, total_pages=1,
                            jobs_per_page=100, next_page=None)),
                       data=[dict(job_id='0134', job_title='Quant Intern', location='Gurgaon', post_date='2026-11-20')])
        detail = '<h1>Quant Intern</h1><div class="aboutCard"><h2>Requirements</h2><p>FINAL REQUIREMENT</p></div>'
        with patch.object(sources.Feed, 'json', return_value=payload) as listing, \
                patch.object(sources.Feed, 'request', return_value=detail) as request:
            jobs = sources.fetch('futuresfirst', require_complete=True)
        self.assertEqual(listing.call_args.kwargs['params']['country'], 'All')
        self.assertEqual(request.call_args.args[0], '/job-details/?job_id=0134')
        self.assertIn('FINAL REQUIREMENT', jobs[0]['raw_json']['descriptionHtml'])
        for invalid in (detail.replace('Quant Intern', 'Other Job'), '<h1>Quant Intern</h1>',
                        '<h1>Quant Intern</h1><div class="aboutCard"><p></p></div>'):
            with patch.object(sources.Feed, 'json', return_value=payload), \
                    patch.object(sources.Feed, 'request', return_value=invalid):
                with self.assertRaises(ValueError):
                    sources.fetch('futuresfirst', require_complete=True)
        for changed in (dict(payload, data=[]), dict(payload, data=payload['data'] * 2),
                        dict(payload, meta=dict(total_jobs=2, pagination=payload['meta']['pagination']))):
            with patch.object(sources.Feed, 'json', return_value=changed), \
                    patch.object(sources.Feed, 'request', return_value=detail):
                with self.assertRaises(ValueError):
                    sources.fetch('futuresfirst', require_complete=True)

    def test_icici_public_transport_validates_client_and_authenticated_response(self):
        text = icici_client()
        transport = sources.icici_public_transport(text)
        self.assertEqual(transport, (bytes(range(32)), 'public-v1:'))
        self.assertEqual(sources.icici_public_data(icici_response([dict(JobID='123')]), transport), [dict(JobID='123')])
        for invalid in ('<html/>', text.replace('function a104_0x35d0()', 'function changed()')):
            with self.subTest(client=invalid[:30]), self.assertRaises(ValueError):
                sources.icici_public_transport(invalid)
        encoded = base64.b64encode(b'AES-GCM').decode().rstrip('=').translate(str.maketrans(
            'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/',
            'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+/'))
        with self.assertRaises(ValueError):
            sources.icici_public_transport(text.replace(encoded, 'd3jvbMC'))
        good = icici_response([dict(JobID='123')])
        for bad in (dict(good, ResponseCode=401), dict(good, Data=None), dict(good, Data='other:'),
                    dict(good, Data='public-v1:invalid!'), dict(good, Data=good['Data'][:-4] + 'AAAA'),
                    icici_response(dict(not_a_list=True)), icici_response([None])):
            with self.subTest(response=type(bad['Data']).__name__), self.assertRaises(ValueError):
                sources.icici_public_data(bad, transport)

    def test_icici_imports_full_public_descriptions_and_preserves_partial_coverage(self):
        homepage = '<script src="/CareerApplicant/static/js/main.1234abcd.chunk.js"></script>'
        item = dict(JobID='123', f_jobId='123', JobTitle='Credit Analyst', f_isDelete=0)
        deleted = dict(item, JobID='124', f_jobId='124', f_isDelete=1)
        custom = '<style>HIDDEN STYLE</style><p>CUSTOM FINAL REQUIREMENT</p><script>HIDDEN SCRIPT</script>'
        detail = dict(item, JD='', f_description='base64;' + base64.b64encode(quote(custom).encode()).decode(),
                      Location='Mumbai', Department='Credit')
        responses = [icici_response([item, deleted], count=2), icici_response([detail])]
        coverage = {}
        with patch.object(sources.Feed, 'request', side_effect=[homepage, icici_client()]) as pages, \
                patch.object(sources.Feed, 'json', side_effect=responses) as api:
            jobs = sources.fetch('icici', coverage=coverage)
        self.assertEqual(len(jobs), 1)
        self.assertFalse(coverage['complete'])
        self.assertEqual(api.call_count, 2)  # Deleted postings never request details.
        self.assertEqual(api.call_args.args[0], '/CareerApplicantApi/Career/getSingleJob/1/123')
        self.assertIn('CUSTOM FINAL REQUIREMENT', jobs[0]['raw_json']['descriptionHtml'])
        self.assertNotIn('HIDDEN', jobs[0]['raw_json']['descriptionHtml'])
        self.assertEqual(jobs[0]['url'], 'https://careers.icici.bank.in/CareerApplicant/Career/job-details/123')
        self.assertEqual(pages.call_count, 2)
        combined = dict(detail, JD='<p>STANDARD REQUIREMENT</p>', f_description=quote(custom))
        with patch.object(sources.Feed, 'request', side_effect=[homepage, icici_client()]), \
                patch.object(sources.Feed, 'json', side_effect=[responses[0], icici_response([combined])]):
            combined_jobs = sources.fetch('icici')
        self.assertIn('STANDARD REQUIREMENT', combined_jobs[0]['raw_json']['descriptionHtml'])
        self.assertIn('CUSTOM FINAL REQUIREMENT', combined_jobs[0]['raw_json']['descriptionHtml'])
        with patch.object(sources.Feed, 'request', side_effect=[homepage, icici_client()]), \
                patch.object(sources.Feed, 'json', side_effect=responses), self.assertRaises(ValueError):
            sources.fetch('icici', require_complete=True)
        for bad in (dict(detail, JobID='999'), dict(detail, JobTitle='Other'), dict(detail, JD=None),
                    dict(detail, JD='', f_description=''), dict(detail, f_description='base64;invalid!')):
            with self.subTest(fields=list(bad)), \
                    patch.object(sources.Feed, 'request', side_effect=[homepage, icici_client()]), \
                    patch.object(sources.Feed, 'json', side_effect=[responses[0], icici_response([bad])]), \
                    self.assertRaises(ValueError):
                sources.fetch('icici')
        for bad_list in (icici_response([item], count=2), icici_response([item, item], count=2),
                         icici_response([dict(item, JobID='../../')], count=1)):
            with patch.object(sources.Feed, 'request', side_effect=[homepage, icici_client()]), \
                    patch.object(sources.Feed, 'json', side_effect=[bad_list, responses[1]]), \
                    self.assertRaises(ValueError):
                sources.fetch('icici', require_complete=True)

    def test_unavailable_sources_make_no_requests(self):
        for key in ('clutch',):
            with patch.object(sources.requests.Session, 'request') as request:
                with self.assertRaises(ValueError):
                    sources.fetch(key)
                request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
