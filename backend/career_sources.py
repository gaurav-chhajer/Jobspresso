"""Allowlisted public career feeds; complete snapshots or explicit failures.

Descriptions are retrieved separately for eligible scoring work, avoiding a
description request for every worldwide vacancy during the evening fetch.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import logging
import re
import time
from email.utils import parsedate_to_datetime
from html import escape, unescape
from html.parser import HTMLParser
from threading import Event
from urllib.parse import quote, unquote, urljoin, urlsplit
from xml.etree import ElementTree

import requests

MAX_BYTES = 8 * 1024 * 1024
MAX_LISTINGS = 10000
MAX_PAGES = 1000
MAX_DESCRIPTION = 250000
NETFLIX_STATUS_BATCH = 100
NETFLIX_MAX_EXACT_RECOVERIES = 100
LEVER_PAGE_SIZE = 100
CONNECT_TIMEOUT_SECONDS = 15
READ_TIMEOUT_SECONDS = 60
SOURCE_READ_ATTEMPTS = 3
SOURCES = {
    'yc': ('Y Combinator startup jobs', 'yc', 'https://www.ycombinator.com'),
    'two_dots': ('Two Dots', 'yc_company', 'https://www.ycombinator.com'),
    'synechron': ('Synechron', 'workday', 'https://synechron.wd1.myworkdayjobs.com'),
    'hsbc': ('HSBC', 'eightfold', 'https://portal.careers.hsbc.com'),
    'postman': ('Postman', 'workday', 'https://postman.wd108.myworkdayjobs.com'),
    'cvent': ('Cvent', 'jibe', 'https://careers.cvent.com'),
    'zs': ('ZS', 'jibe', 'https://jobs.zs.com'),
    'icici': ('ICICI Bank', 'icici', 'https://careers.icici.bank.in'),
    'wipro': ('Wipro', 'sap', 'https://careers.wipro.com'),
    'idfc': ('IDFC FIRST Bank', 'phenom', 'https://careers.idfcfirst.bank.in'),
    'futuresfirst': ('Futures First', 'futuresfirst', 'https://futuresfirst.com'),
    'sapient': ('Publicis Sapient', 'sitemap', 'https://careers.publicissapient.com'),
    'hotstar': ('JioHotstar (JioStar)', 'workday', 'https://jiostar.wd102.myworkdayjobs.com'),
    'dpworld': ('DP World', 'oracle', 'https://ehpv.fa.em2.oraclecloud.com'),
    'bofa': ('Bank of America', 'workday', 'https://ghr.wd1.myworkdayjobs.com'),
    'jpmorgan': ('JPMorgan Chase', 'oracle', 'https://jpmc.fa.oraclecloud.com'),
    'morganstanley': ('Morgan Stanley', 'morgan', 'https://www.morganstanley.com'),
    'barclays': ('Barclays', 'talentbrew', 'https://search.jobs.barclays'),
    'nomura': ('Nomura', 'saphtml', 'https://careers.nomura.com'),
    'pwc': ('PwC', 'workday', 'https://pwc.wd3.myworkdayjobs.com'),
    'google': ('Google', 'google', 'https://www.google.com'),
    'amazon': ('Amazon (India)', 'amazon', 'https://www.amazon.jobs'),
    'apple': ('Apple (India)', 'apple', 'https://jobs.apple.com'),
    'netflix': ('Netflix', 'eightfold', 'https://explore.jobs.netflix.net'),
    'microsoft': ('Microsoft', 'pcsx', 'https://apply.careers.microsoft.com'),
    'meta': ('Meta', 'meta_sitemap', 'https://www.metacareers.com'),
    'salesforce': ('Salesforce', 'workday', 'https://salesforce.wd12.myworkdayjobs.com'),
    'adobe': ('Adobe', 'workday', 'https://adobe.wd5.myworkdayjobs.com'),
    'slack': ('Slack', 'workday', 'https://salesforce.wd12.myworkdayjobs.com'),
    'airbnb': ('Airbnb', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'notion': ('Notion', 'ashby', 'https://api.ashbyhq.com'),
    'zoom': ('Zoom', 'workday', 'https://zoom.wd5.myworkdayjobs.com'),
    # Sources discovered through the PDF career pages. Blocked entries await
    # verification of their feed identity and listing/detail behavior.
    'supabase': ('Supabase', 'ashby', 'https://api.ashbyhq.com'),
    'camunda': ('Camunda', 'ashby', 'https://api.ashbyhq.com'),
    'livekit': ('LiveKit', 'ashby', 'https://api.ashbyhq.com'),
    'cloudlinux': ('CloudLinux', 'workable', 'https://apply.workable.com'),
    'clutch': ('Clutch', 'blocked', 'https://clutch.io/careers'),
    'fingerprint': ('Fingerprint', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'clearer': ('Clearer', 'lever', 'https://api.lever.co'),
    'instrumentl': ('Instrumentl', 'lever', 'https://api.lever.co'),
    'xapo': ('Xapo Bank', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'sourcegraph': ('Sourcegraph', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'passion': ('Passion.io', 'workable', 'https://apply.workable.com'),
    'duckduckgo': ('DuckDuckGo', 'ashby', 'https://api.ashbyhq.com'),
    'safetywing': ('SafetyWing', 'pinpoint', 'https://safetywing.pinpointhq.com'),
    'alpaca': ('Alpaca', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'atticus': ('Atticus', 'ashby', 'https://api.ashbyhq.com'),
    'counterpart': ('Counterpart', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'happyco': ('HappyCo', 'lever', 'https://api.lever.co'),
    'metabase': ('Metabase', 'lever', 'https://api.lever.co'),
    'paradox': ('Paradox', 'workday', 'https://workday.wd5.myworkdayjobs.com'),
    'superside': ('Superside', 'lever', 'https://api.lever.co'),
    'coinmarketcap': ('CoinMarketCap', 'lever', 'https://api.lever.co'),
    'vrchat': ('VRChat', 'lever', 'https://api.lever.co'),
    'raya': ('Raya', 'lever', 'https://api.lever.co'),
    'canonical': ('Canonical', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'circle': ('Circle', 'phenom', 'https://careers.circle.com'),
    'uscreen': ('Uscreen', 'bamboohr', 'https://uscreen.bamboohr.com'),
    'kindred': ('Kindred', 'ashby', 'https://api.ashbyhq.com'),
    'wishpond': ('Wishpond', 'lever', 'https://api.lever.co'),
    'kinsta': ('Kinsta', 'lever', 'https://api.lever.co'),
    'assemblyai': ('AssemblyAI', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'highlevel': ('HighLevel', 'lever', 'https://api.lever.co'),
    'gitlab': ('GitLab', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'grafana': ('Grafana Labs', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'wikimedia': ('Wikimedia Foundation', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'remote': ('Remote.com', 'remote', 'https://apply.remote.com'),
    'atlassian': ('Atlassian', 'atlassian', 'https://www.atlassian.com'),
    'toptal': ('Toptal', 'lever', 'https://api.lever.co'),
    'deel': ('Deel', 'deel', 'https://www.deel.com'),
    'elastic': ('Elastic', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'zapier': ('Zapier', 'ashby', 'https://api.ashbyhq.com'),
    'automattic': ('Automattic', 'automattic', 'https://automattic.com'),
    'shopify': ('Shopify', 'shopify', 'https://www.shopify.com'),
    'github': ('GitHub', 'jibe', 'https://www.github.careers'),
    'drivetrain': ('Drivetrain', 'lever_paged', 'https://api.lever.co'),
    'smartworking': ('Smart Working Solutions', 'lever', 'https://api.lever.co'),
    'sprinto': ('Sprinto', 'lever', 'https://api.lever.co'),
    'jobgether': ('Jobgether (hiring platform)', 'lever_paged', 'https://api.lever.co'),
    'weekday': ('Weekday (hiring platform)', 'lever', 'https://api.lever.co'),
    'apryse': ('Apryse', 'lever', 'https://api.lever.co'),
    'twilio': ('Twilio', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'ocrolus': ('Ocrolus', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'chainguard': ('Chainguard', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'minio': ('MinIO', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'renaissance': ('Renaissance Learning', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'logicgate': ('LogicGate', 'ashby', 'https://api.ashbyhq.com'),
    'faire': ('Faire', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'cengage': ('Cengage Group', 'workday', 'https://cengage.wd5.myworkdayjobs.com'),
    'vgs': ('VGS (Very Good Security)', 'lever', 'https://api.lever.co'),
    'usergems': ('UserGems', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'abnormal': ('Abnormal AI', 'abnormal_careers', 'https://abnormal.ai'),
    'hpe': ('Hewlett Packard Enterprise', 'phenom', 'https://careers.hpe.com'),
    'cloudbeds': ('Cloudbeds', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'missionwired': ('MissionWired', 'lever', 'https://api.lever.co'),
    'patreon': ('Patreon', 'ashby', 'https://api.ashbyhq.com'),
    'teikametrics': ('Teikametrics', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'workera': ('Workera', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'valtech': ('Valtech', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'schneidergeospatial': ('Schneider Geospatial', 'lever', 'https://api.lever.co'),
    'protective': ('Protective Life', 'lever', 'https://api.lever.co'),
    'phdata': ('phData', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'upstart': ('Upstart', 'greenhouse', 'https://boards-api.greenhouse.io'),
    'akamai': ('Akamai Technologies', 'oracle', 'https://fa-extu-saasfaprod1.fa.ocs.oraclecloud.com'),
    'awesomemotive': ('Awesome Motive', 'workable', 'https://apply.workable.com'),
    'docker': ('Docker', 'ashby', 'https://api.ashbyhq.com'),
    'himsandhers': ('Hims & Hers', 'ashby', 'https://api.ashbyhq.com'),
    'constructor': ('Constructor', 'ashby', 'https://api.ashbyhq.com'),
    'resilinc': ('Resilinc', 'lever', 'https://api.lever.co'),
    'workiva': ('Workiva', 'workday', 'https://workiva.wd503.myworkdayjobs.com'),
    'kong': ('Kong', 'ashby', 'https://api.ashbyhq.com'),
    'standardchartered': ('Standard Chartered', 'sap', 'https://jobs.standardchartered.com'),
    'tiaa': ('TIAA', 'workday', 'https://tiaa.wd1.myworkdayjobs.com'),
    'nielseniq': ('NielsenIQ', 'smartrecruiters', 'https://api.smartrecruiters.com'),
    'whatfix': ('Whatfix', 'trakstar', 'https://whatfix101.hire.trakstar.com'),
    'nike': ('Nike', 'workday', 'https://nike.wd1.myworkdayjobs.com'),
}
VERIFIED_WORLDWIDE_SOURCES = ('supabase', 'camunda', 'livekit', 'atticus', 'alpaca',
                              'canonical', 'kindred', 'assemblyai', 'instrumentl',
                              'sourcegraph', 'happyco', 'wishpond', 'xapo',
                              'counterpart', 'clearer', 'metabase', 'coinmarketcap',
                              'superside', 'fingerprint', 'vrchat', 'kinsta', 'raya',
                              'cloudlinux', 'passion', 'safetywing', 'duckduckgo',
                              'highlevel', 'gitlab', 'grafana', 'wikimedia', 'remote',
                              'atlassian', 'toptal', 'deel', 'elastic', 'zapier',
                              'automattic', 'shopify', 'github', 'drivetrain',
                              'smartworking', 'sprinto', 'jobgether', 'weekday', 'yc',
                              'apryse', 'twilio', 'ocrolus', 'chainguard', 'minio', 'renaissance',
                              'logicgate', 'faire', 'cengage', 'vgs', 'usergems', 'abnormal',
                              'cloudbeds', 'missionwired', 'patreon', 'teikametrics', 'workera',
                              'valtech', 'schneidergeospatial', 'protective', 'phdata', 'upstart', 'akamai',
                              'awesomemotive', 'docker', 'himsandhers', 'constructor', 'resilinc', 'workiva', 'kong',
                              'circle', 'microsoft', 'meta', 'paradox', 'futuresfirst', 'icici')
BOARD_SLUGS = {'instrumentl': 'Instrumentl', 'sourcegraph': 'sourcegraph91',
               'xapo': 'xapo61', 'clearer': 'Clearer', 'highlevel': 'gohighlevel',
               'grafana': 'grafanalabs', 'duckduckgo': 'duck-duck-go',
               'automattic': 'automatticcareers', 'smartworking': 'smart-working-solutions',
               'sprinto': 'Sprinto', 'weekday': 'weekdayworks', 'ocrolus': 'ocrolusinc',
               'renaissance': 'renaissancelearning-nam', 'vgs': 'verygoodsecurity',
               'missionwired': 'MissionWired', 'logicgate': 'LogicGate',
               'schneidergeospatial': 'schneidergis', 'himsandhers': 'hims-and-hers',
               'two_dots': 'two-dots'}
WORKDAY = {'synechron': ('synechron', 'SynechronCareers'), 'hotstar': ('jiostar', 'JioStar'), 'bofa': ('ghr', 'lateral-us'),
           'postman': ('postman', 'careers'), 'pwc': ('pwc', 'Global_Experienced_Careers'),
           'salesforce': ('salesforce', 'External_Career_Site'),
           'adobe': ('adobe', 'external_experienced'), 'slack': ('salesforce', 'Slack'),
           'cengage': ('cengage', 'CengageNorthAmericaCareers'),
           'workiva': ('workiva', 'careers'), 'zoom': ('zoom', 'Zoom'),
           'tiaa': ('tiaa', 'Search'), 'nike': ('nike', 'nke'), 'paradox': ('workday', 'Workday')}
ORACLE = {'dpworld': 'CX_1', 'jpmorgan': 'CX_1001', 'akamai': 'CX_1'}
WORKABLE_ACCOUNTS = {'cloudlinux': 'cloudlinux-1', 'passion': 'passionio', 'awesomemotive': 'awesomemotive'}
# Sources stay here until live listing and full-description checks pass.
# Paginated sources retain validated observations and report incomplete coverage.
UNVERIFIED_SOURCES = frozenset()


class Page(HTMLParser):
    def __init__(self, text, scope_id=None):
        super().__init__(convert_charrefs=True)
        self.links, self.structured, self.attributes = [], [], []
        self.anchor, self.script, self.parts = None, False, []
        self.scope_id, self.scope_depth = scope_id, 0
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.attributes.append(attrs)
        if self.scope_id and attrs.get('id') == self.scope_id:
            self.scope_depth = 1
        elif self.scope_depth and tag not in ('br', 'hr', 'img', 'input', 'meta', 'link', 'source', 'wbr'):
            self.scope_depth += 1
        if tag == 'a' and attrs.get('href') and (self.scope_id is None or self.scope_depth):
            self.anchor = [attrs, []]
        if tag == 'script' and attrs.get('type') == 'application/ld+json':
            self.script, self.parts = True, []

    def handle_data(self, data):
        if self.anchor is not None:
            self.anchor[1].append(data)
        if self.script:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.anchor is not None:
            self.links.append((self.anchor[0], ''.join(self.anchor[1]).strip()))
            self.anchor = None
        if tag == 'script' and self.script:
            self.structured.append(json.loads(''.join(self.parts)))
            self.script = False
        if self.scope_depth and tag not in ('br', 'hr', 'img', 'input', 'meta', 'link', 'source', 'wbr'):
            self.scope_depth -= 1

    def handle_startendtag(self, tag, attrs):
        self.attributes.append(dict(attrs))


class Feed:
    def __init__(self, key, deadline, *, stop=None):
        if key not in SOURCES or SOURCES[key][1] == 'blocked':
            raise ValueError('Career source is not verified for automated fetching')
        if stop is not None and not isinstance(stop, Event):
            raise ValueError('Career cancellation must be a threading event')
        self.key, self.origin, self.deadline = key, SOURCES[key][2], deadline
        self.stop = stop
        self.progress = dict(page=None, expected=None, advertised=None, batch_rows=None)
        self.session = requests.Session()
        if key in ('futuresfirst', 'icici'):
            self.session.headers['User-Agent'] = 'StudentConnect/1.0 (public careers reader)'

    def check_stopped(self):
        if self.stop is not None and self.stop.is_set():
            raise RuntimeError('Career feed stopped; snapshot withheld')

    def request(self, path, *, data=None, params=None):
        url = urljoin(self.origin + '/', path)
        hosts = {urlsplit(self.origin).netloc}
        if self.key == 'deel':
            hosts.add('jobs.deel.com')  # Official listing links publish details on this host.
        if self.key == 'futuresfirst':
            hosts.add('insight.futuresfirst.com')  # Official careers page publishes this listing feed.
        if urlsplit(url).scheme != 'https' or urlsplit(url).netloc not in hosts:
            raise ValueError('Career request must stay on its allowlisted host')
        # All Feed requests are read-only listings/searches or job details, including
        # search POSTs. Never retry certificate failures, permanent HTTP rejections
        # or bad data. Provider cooldowns must fit inside the same fetch deadline.
        for attempt in range(SOURCE_READ_ATTEMPTS):
            self.check_stopped()
            remaining = self.deadline - time.monotonic()
            if remaining < 1:
                raise ValueError('Career feed time budget exhausted; snapshot withheld')
            try:
                return self._request_once(url, data, params, remaining)
            except requests.exceptions.SSLError:
                raise
            except requests.HTTPError as error:
                response = error.response
                if response is None or response.status_code not in (429, 502, 503, 504):
                    raise
                delay = 5 * 2 ** attempt
                retry = response.headers.get('Retry-After')
                if isinstance(retry, str) and len(retry) <= 80:
                    if re.fullmatch(r'[0-9]{1,8}', retry):
                        delay = max(delay, int(retry))
                    else:
                        try:
                            target = parsedate_to_datetime(retry)
                            seconds = target.timestamp() - time.time() if target.tzinfo is not None else 0
                        except (ValueError, TypeError, OverflowError, OSError):
                            seconds = 0  # Invalid optional metadata cannot instruct a retry.
                        delay = max(delay, seconds)
                if attempt == SOURCE_READ_ATTEMPTS - 1 or self.deadline - time.monotonic() <= delay + 1:
                    raise
                logging.getLogger(__name__).warning('Career read temporarily unavailable: source=%s status=%s attempt=%s retry_seconds=%s',
                                                   self.key, response.status_code, attempt + 1, delay)
                if self.stop is None:
                    time.sleep(delay)
                else:
                    self.stop.wait(delay)
                    self.check_stopped()
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as error:
                delay = 2 ** attempt
                if attempt == SOURCE_READ_ATTEMPTS - 1 or self.deadline - time.monotonic() <= delay + 1:
                    raise
                logging.getLogger(__name__).warning('Career read interrupted: source=%s error=%s attempt=%s retry_seconds=%s',
                                                   self.key, type(error).__name__, attempt + 1, delay)
                if self.stop is None:
                    time.sleep(delay)
                else:
                    self.stop.wait(delay)
                    self.check_stopped()

    def _request_once(self, url, data, params, remaining):
        with self.session.request('POST' if data is not None else 'GET', url,
                                  json=data, params=params,
                                  timeout=(min(CONNECT_TIMEOUT_SECONDS, remaining),
                                           min(READ_TIMEOUT_SECONDS, remaining)),
                                  allow_redirects=False, stream=True) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError('Career feed redirected or returned an unexpected status')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                self.check_stopped()
                size += len(chunk)
                if size > MAX_BYTES or time.monotonic() >= self.deadline:
                    raise ValueError('Career response exceeded its size or time budget')
                chunks.append(chunk)
            self.check_stopped()
            return b''.join(chunks).decode('utf-8')

    def json(self, path, **kwargs):
        value = json.loads(self.request(path, **kwargs))
        if not isinstance(value, dict):
            raise ValueError('Career feed must return an object')
        return value

    def close(self):
        self.session.close()


class Description(HTMLParser):
    """Capture the verified SAP jobdescription element, preserving full HTML."""
    def __init__(self, text, job_class="jobdescription"):
        super().__init__(convert_charrefs=False)
        self.job_class = job_class
        self.depth, self.parts, self.wipro_label = 0, [], False
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if self.depth:
            self.parts.append(self.get_starttag_text())
            if tag not in ('br', 'hr', 'img', 'input', 'meta', 'link'):
                self.depth += 1
        elif (self.job_class in dict(attrs).get('class', '').split() or
              self.wipro_label and tag == 'span' and 'rtltextaligneligible' in dict(attrs).get('class', '').split()):
            self.depth = 1
            self.wipro_label = False

    def handle_endtag(self, tag):
        if self.depth:
            self.depth -= 1
            if self.depth:
                self.parts.append('</' + tag + '>')

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)
        elif data.strip().startswith('Job Description:'):
            self.wipro_label = True

    def handle_startendtag(self, tag, attrs):
        if self.depth:
            self.parts.append(self.get_starttag_text())

    def handle_entityref(self, name):
        if self.depth:
            self.parts.append('&' + name + ';')

    def handle_charref(self, name):
        if self.depth:
            self.parts.append('&#' + name + ';')


def total(value):
    if type(value) is not int or not 0 <= value <= MAX_LISTINGS:
        raise ValueError('Career listing count is invalid or exceeds the cycle limit')
    return value


def job(key, identifier, title, location, url, version='', description=None, department=None, employment=None):
    if not isinstance(title, str) or not title.strip() or len(title) > 1000:
        raise ValueError('Career title is invalid')
    if type(identifier) not in (str, int):
        raise ValueError('Career identifier is invalid')
    identifier = str(identifier)
    if not identifier or len(identifier) > 300:
        raise ValueError('Career identifier is invalid')
    if not isinstance(url, str) or len(url) > 4000 or urlsplit(url).scheme != 'https':
        raise ValueError('Career job URL is invalid')
    if location is not None and (not isinstance(location, str) or len(location) > 4000):
        raise ValueError('Career location is invalid')
    raw = dict(career_source=key, listing_version=hashlib.sha256(
        json.dumps([identifier, title, location, url, version, employment], sort_keys=True).encode()).hexdigest())
    if employment:
        if not isinstance(employment, str) or len(employment) > 200:
            raise ValueError('Career employment type is invalid')
        raw['employmentType'] = employment
    if description:
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
            raise ValueError('Career description exceeds its limit')
        raw['descriptionHtml'] = description
    return dict(external_id=identifier, title=title, location=location,
                department=department, url=url, raw_json=raw)


def structured_job(text):
    for value in Page(text).structured:
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, dict) and item.get('@type') == 'JobPosting':
                return item
    raise ValueError('Full structured job description is unavailable')


class GoogleResultCards(HTMLParser):
    """Capture result cards or the selected description, preserving nested HTML."""
    def __init__(self, text, detail=False):
        super().__init__(convert_charrefs=False)
        self.target_tag, self.target_class = ('div', 'DkhPwc') if detail else ('li', 'lLd3Je')
        self.fragments, self.parts, self.depth = [], [], 0
        self.feed(text)
        if self.depth:
            raise ValueError('Google result card is incomplete')

    def handle_starttag(self, tag, attrs):
        if not self.depth and not (tag == self.target_tag and self.target_class in dict(attrs).get('class', '').split()):
            return
        self.parts.append(self.get_starttag_text())
        if tag not in ('area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'):
            self.depth += 1

    def handle_startendtag(self, tag, attrs):
        if self.depth:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.depth:
            self.parts.append('</' + tag + '>')
            self.depth -= 1
            if not self.depth:
                self.fragments.append(''.join(self.parts))
                self.parts = []

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)

    def handle_entityref(self, name):
        if self.depth:
            self.parts.append('&' + name + ';')

    def handle_charref(self, name):
        if self.depth:
            self.parts.append('&#' + name + ';')


def google_cards(text):
    cards = []
    for html in GoogleResultCards(text).fragments:
        links = [urlsplit(attrs['href']).path for attrs, _ in Page(html).links
                 if re.fullmatch(r'jobs/results/\d+-[^/?#]+', urlsplit(attrs['href']).path)]
        title = re.search(r'<h3 class="(?:Ki3IFe|QJPWVe)">(.*?)</h3>', html, re.S)
        if not links or title is None:
            raise ValueError('Google result identity is unavailable')
        places = re.findall(r'<span class="r0wTof\s*">(.*?)</span>', html, re.S)
        location = '; '.join(dict.fromkeys(unescape(re.sub('<[^>]*>', '', place)) for place in places)) or None
        path = links[0]
        cards.append((path.split('/')[2].split('-')[0], unescape(re.sub('<[^>]*>', '', title[1])),
                      location, 'https://www.google.com/about/careers/applications/' + path, html))
    return cards


def apple_data(text, section):
    marker = 'window.__staticRouterHydrationData = JSON.parse('
    if marker not in text:
        raise ValueError('Apple career page data is unavailable')
    encoded = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])[0]
    if not isinstance(encoded, str):
        raise ValueError('Apple career page data is invalid')
    payload = json.loads(encoded)
    if not isinstance(payload, dict) or payload.get('errors'):
        raise ValueError('Apple career page reported an error')
    value = payload['loaderData'][section]
    if not isinstance(value, dict):
        raise ValueError('Apple career page section is invalid')
    return value


def apple_location(item):
    places = item['locations']
    if (not isinstance(places, list) or any(not isinstance(place, dict) for place in places) or
            any(place.get(field) is not None and not isinstance(place[field], str)
                for place in places for field in ('city', 'stateProvince', 'countryName'))):
        raise ValueError('Apple career locations are invalid')
    return '; '.join(dict.fromkeys(', '.join(filter(None, (place.get('city'), place.get('stateProvince'),
                                                           place.get('countryName')))) for place in places)) or None


def fetch(key, deadline=None, *, require_complete=False, coverage=None, stop=None):
    """Return validated jobs; optional coverage records whether every listing was confirmed."""
    if coverage is not None:
        if not isinstance(coverage, dict):
            raise ValueError('Career coverage observation must be an object')
        coverage['complete'] = True
    from backend.job_ingestion import deduplicate, mode_for_source
    mode = mode_for_source(key)
    feed = Feed(key, deadline if deadline is not None else time.monotonic() + 300, stop=stop)
    try:
        feed.check_stopped()
        rows = []
        try:
            if coverage is not None and key in ('wipro', 'jpmorgan', 'pwc', 'bofa', 'salesforce', 'microsoft', 'meta') and not require_complete:
                _listings(feed, rows, allow_count_changes=True)
            else:
                _listings(feed, rows)
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            if require_complete or mode != 'observed' or not rows:
                raise
            if coverage is not None:
                coverage['complete'] = False
            # Only fixed local messages are safe; external exception text can
            # contain response bodies, URLs or credentials. Local raise sites
            # identify other validation failures without exposing those values.
            reasons = {
                'Career feed time budget exhausted; snapshot withheld': 'deadline_exhausted',
                'Career response exceeded its size or time budget': 'response_size_or_deadline_exceeded',
                'Career listing count changed; snapshot withheld': 'listing_count_changed_or_invalid_items',
                'Career pagination ended before the advertised count': 'pagination_ended_early',
                'Career pagination returned too many jobs': 'pagination_exceeded_count',
                'Career pagination limit reached; snapshot withheld': 'page_limit_reached',
                'Google career result count is unavailable': 'google_count_missing',
                'Google result identity is unavailable': 'google_identity_missing',
                'Google result card is incomplete': 'google_card_incomplete',
                'Workday job path is invalid': 'workday_path_invalid',
            }
            reason = (reasons.get(error.args[0], 'validation_failed')
                      if type(error) is ValueError and len(error.args) == 1 and isinstance(error.args[0], str)
                      else 'request_failed' if isinstance(error, requests.RequestException) else 'invalid_response_shape')
            location = 'unavailable'
            trace = error.__traceback__
            while trace is not None:
                if trace.tb_frame.f_code.co_filename == __file__:
                    location = '%s:%s' % (trace.tb_frame.f_code.co_name, trace.tb_lineno)
                trace = trace.tb_next
            response = error.response if isinstance(error, requests.RequestException) else None
            logging.getLogger(__name__).warning(
                'Incomplete observations retained: source=%s rows=%s error=%s reason=%s '
                'page=%s expected=%s advertised=%s batch_rows=%s location=%s http_status=%s',
                key, len(rows), type(error).__name__, reason, feed.progress['page'],
                feed.progress['expected'], feed.progress['advertised'], feed.progress['batch_rows'],
                location, response.status_code if response is not None else 'unavailable')
        feed.check_stopped()
        if len(rows) > MAX_LISTINGS or mode == 'snapshot' and len({row['external_id'] for row in rows}) != len(rows):
            raise ValueError('Career snapshot is oversized or contains duplicate jobs')
        if feed.progress.get('coverage_incomplete') is True:
            if require_complete:
                raise ValueError('Career feed contains unavailable source records; complete coverage unconfirmed')
            if coverage is not None:
                coverage['complete'] = False
        if mode == 'observed' and len({row['external_id'] for row in rows}) != len(rows):
            if require_complete:
                raise ValueError('Repeated pagination cannot confirm complete source coverage')
            logging.getLogger(__name__).warning('Repeated paginated observations: source=%s rows=%s', key, len(rows))
            if coverage is not None:
                coverage['complete'] = False
        rows = deduplicate(rows, mode)
        # The same senior-title rule already governs eligibility in the pipeline.
        # Apply it before transfer to keep large enterprise snapshots bounded.
        from backend.pipeline_skeleton import SENIOR_TITLE_KEYWORDS
        # Some boards only publish senior roles. Preserve their real postings in
        # the shared inventory; matching still applies the user's eligibility rules.
        if key not in ('uscreen', 'clearer', 'raya', 'logicgate'):
            rows = [row for row in rows if not any(word in row['title'].lower() for word in SENIOR_TITLE_KEYWORDS)]
        if mode == 'snapshot' and len(rows) > 5000:
            raise ValueError('Eligible career snapshot exceeds the hosted job limit')
        return rows
    finally:
        feed.close()


def _netflix_open_status(feed, identifiers):
    statuses = {}
    identifiers = sorted(identifiers)
    for offset in range(0, len(identifiers), NETFLIX_STATUS_BATCH):
        batch = identifiers[offset:offset + NETFLIX_STATUS_BATCH]
        value = feed.json('/api/apply/v2/jobs/open',
                          params=dict(domain='netflix.com', pids=','.join(batch)))
        if set(value) != set(batch) or any(type(opened) is not bool for opened in value.values()):
            raise ValueError('Netflix open-status inventory is incomplete or invalid')
        statuses.update(value)
    return statuses


def _netflix_exact_listing(feed, identifier):
    record = structured_job(feed.request('/careers/job/' + identifier))
    url = record.get('url')
    parsed = urlsplit(url) if isinstance(url, str) else None
    employer = record.get('hiringOrganization')
    if (parsed is None or len(url) > 4000 or any(ord(char) < 33 for char in url) or
            parsed.scheme != 'https' or parsed.netloc != urlsplit(feed.origin).netloc or
            re.search(r'%(?![0-9a-fA-F]{2})', parsed.path) or
            not re.fullmatch('/careers/job/' + identifier + r'(?:-[^/\\]+)?/?', parsed.path) or
            not isinstance(employer, dict) or employer.get('name') != 'Netflix'):
        raise ValueError('Netflix exact posting identity changed')
    description = record.get('description')
    if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION:
        raise ValueError('Netflix exact posting description is unavailable')
    places = record.get('jobLocation') or []
    places = [places] if isinstance(places, dict) else places
    if not isinstance(places, list) or len(places) > 50:
        raise ValueError('Netflix exact posting locations are invalid')
    locations = []
    for place in places:
        address = place.get('address') if isinstance(place, dict) else None
        if not isinstance(address, dict):
            raise ValueError('Netflix exact posting address is invalid')
        parts = []
        for field in ('addressLocality', 'addressRegion', 'addressCountry'):
            value = address.get(field)
            if field == 'addressCountry' and isinstance(value, dict):
                value = value.get('name')
                if not isinstance(value, str) or not value.strip():
                    raise ValueError('Netflix exact posting country is invalid')
            if value is not None:
                if not isinstance(value, str) or len(value) > 1000:
                    raise ValueError('Netflix exact posting location text is invalid')
                if value.strip():
                    parts.append(value.strip())
        if parts:
            locations.append(', '.join(parts))
    employment = record.get('employmentType')
    if isinstance(employment, list) and all(isinstance(value, str) for value in employment):
        employment = ', '.join(employment)
    if employment is not None and (not isinstance(employment, str) or len(employment) > 200):
        raise ValueError('Netflix exact posting employment type is invalid')
    return job('netflix', identifier, record.get('title'), '; '.join(locations) or None,
               feed.origin + '/careers/job/' + identifier,
               version=hashlib.sha256(description.encode()).hexdigest(), description=description,
               employment=employment)


def _netflix_listings(feed):
    """Reconcile observed pages with independently confirmed active posting IDs."""
    query = dict(domain='netflix.com', num=10, recommended='', profile='', sort_by='new')
    found, conflicts, offset, counts = {}, set(), 0, set()
    for page_number in range(MAX_PAGES):
        payload = feed.json('/api/apply/v2/jobs', params=dict(query, start=offset))
        count, items = total(payload['count']), payload['positions']
        counts.add(count)
        feed.progress.update(page=page_number + 1, expected=count, advertised=count,
                             batch_rows=len(items) if isinstance(items, list) else None)
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError('Netflix career page is invalid')
        if not items:
            break
        for item in items:
            identifier = item['id']
            places = item['locations']
            if type(identifier) is not int or identifier <= 0:
                raise ValueError('Netflix career identifier is invalid')
            if not isinstance(places, list) or any(not isinstance(place, str) for place in places):
                raise ValueError('Netflix career locations are invalid')
            identifier = str(identifier)
            department = item.get('department')
            if len(identifier) > 20 or department is not None and (
                    not isinstance(department, str) or len(department) > 4000):
                raise ValueError('Netflix career metadata is invalid')
            row = job('netflix', identifier, item['name'], '; '.join(places) or None,
                      feed.origin + '/careers/job/' + identifier, version=item.get('t_update'),
                      department=department)
            if identifier in found and found[identifier] != row:
                conflicts.add(identifier)
            found[identifier] = row
        offset += len(items)
        if offset > MAX_LISTINGS:
            raise ValueError('Netflix pagination exceeds its inventory limit')
    else:
        raise ValueError('Netflix pagination limit reached')

    try:
        sitemap = ElementTree.fromstring(feed.request(
            '/careers/sitemap.xml?domain=netflix.com&microsite=netflix.com'))
    except ElementTree.ParseError as error:
        raise ValueError('Netflix official sitemap is invalid') from error
    namespace = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
    if sitemap.tag != namespace + 'urlset':
        raise ValueError('Netflix official sitemap has an unexpected shape')
    identifiers = set(found)
    for element in sitemap.iter(namespace + 'loc'):
        url = element.text
        if not isinstance(url, str) or len(url) > 4000 or any(ord(char) < 33 for char in url):
            raise ValueError('Netflix sitemap URL is invalid')
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or parsed.netloc != urlsplit(feed.origin).netloc:
            raise ValueError('Netflix sitemap URL left its official host')
        if parsed.path.rstrip('/') == '/careers':
            continue
        match = re.fullmatch(r'/careers/job/([0-9]{1,20})(?:-[^/\\]+)?/?', parsed.path)
        if match is None or int(match[1]) <= 0 or re.search(r'%(?![0-9a-fA-F]{2})', parsed.path):
            raise ValueError('Netflix sitemap posting identity is invalid')
        identifiers.add(match[1])
        if len(identifiers) > MAX_LISTINGS:
            raise ValueError('Netflix sitemap exceeds its inventory limit')
    statuses = _netflix_open_status(feed, identifiers)
    active = {identifier for identifier, opened in statuses.items() if opened}
    recover = (active - set(found)) | (conflicts & active)
    if len(recover) > NETFLIX_MAX_EXACT_RECOVERIES:
        raise ValueError('Netflix exact posting recovery limit reached')
    for identifier in sorted(recover):
        found[identifier] = _netflix_exact_listing(feed, identifier)
    # A status change during exact-page recovery cannot establish a stable inventory.
    if _netflix_open_status(feed, identifiers) != statuses:
        raise ValueError('Netflix active inventory changed during reconciliation')
    final = feed.json('/api/apply/v2/jobs', params=dict(query, start=0))
    final_count, first = total(final['count']), final['positions']
    if (len(active) != final_count or not isinstance(first, list) or len(first) > 100 or
            any(not isinstance(item, dict) or type(item.get('id')) is not int or
                str(item['id']) not in active for item in first) or
            bool(first) != bool(final_count)):
        raise ValueError('Netflix active inventory disagrees with the final career listing')
    logging.getLogger(__name__).info(
        'Netflix active inventory reconciled: active=%s recovered=%s closed=%s advertised_counts=%s',
        len(active), len(recover), len(identifiers) - len(active), sorted(counts))
    return [found[identifier] for identifier in sorted(active)]


def icici_public_transport(text):
    """Read the anonymous client's response format without executing its JavaScript.

    Only the verified string-table format is supported. The public transport key
    stays in memory; authentication headers and account credentials are never read.
    A changed client fails explicitly instead of guessing how to decrypt it.
    """
    array = re.search(r"function a104_0x35d0\(\)\{const _0x2baaa7=\[(.*?)\];", text, re.S)
    alphabet = re.search(r"const _0x1f0463='([^']+)'", text)
    if array is None or alphabet is None or len(alphabet[1]) != 65 or len(set(alphabet[1])) != 65:
        raise ValueError('ICICI public client format changed')
    encoded = re.findall(r"'([A-Za-z0-9+/=]*)'", array[1])
    if not 100 <= len(encoded) <= 10000:
        raise ValueError('ICICI public client string table is invalid')
    translation = str.maketrans(alphabet[1][:64], 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/')
    try:
        values = [base64.b64decode(value.translate(translation) + '=' * ((-len(value)) % 4),
                                  validate=True).decode('utf-8') for value in encoded]
    except (ValueError, UnicodeError) as error:
        raise ValueError('ICICI public client string encoding changed') from error
    indices = (0xed, 0x2f3, 0x29f, 0x102, 0x1c4, 0x6b1, 0x513, 0x543, 0x61d, 0x4c1)
    for rotation in range(len(values)):
        numbers = [re.match(r'^[+-]?[0-9]+', values[(index - 0x9c + rotation) % len(values)])
                   for index in indices]
        if any(number is None or len(number[0]) > 15 for number in numbers):
            continue
        a, b, c, d, e, f, g, h, i, j = (int(number[0]) for number in numbers)
        checksum = -a * (b / 2) + c / 3 - d / 4 - e / 5 * (-f / 6) + g / 7 - h / 8 - i / 9 * (-j / 10)
        if checksum != 0x38892:
            continue
        def value(index):
            return values[(index - 0x9c + rotation) % len(values)]
        if (value(0x713) != 'AES-GCM' or value(0x27f) != 'Career/getFeaturedJobs/1'
                or value(0x665) != 'Career/getSingleJob/1/'
                or not re.fullmatch(r'[0-9a-fA-F]{64}', value(0x144))
                or not 1 <= len(value(0x50b)) <= 20):
            raise ValueError('ICICI public response protocol changed')
        return bytes.fromhex(value(0x144)), value(0x50b)
    raise ValueError('ICICI public client table could not be validated')


def icici_public_data(payload, transport):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key, prefix = transport
    data = payload.get('Data')
    if (payload.get('ResponseCode') != 100 or not isinstance(data, str)
            or len(data) > MAX_BYTES or not data.startswith(prefix)):
        raise ValueError('ICICI public response envelope is invalid')
    try:
        encrypted = base64.b64decode(data[len(prefix):], validate=True)
        if len(encrypted) < 28:
            raise ValueError('ICICI public response is truncated')
        result = json.loads(AESGCM(key).decrypt(encrypted[:12], encrypted[12:], None))
    except (InvalidTag, ValueError, UnicodeError) as error:
        raise ValueError('ICICI public response could not be authenticated or decoded') from error
    if not isinstance(result, list) or len(result) > MAX_LISTINGS or any(not isinstance(row, dict) for row in result):
        raise ValueError('ICICI public jobs must be a bounded list of objects')
    return result


def _listings(feed, rows=None, *, allow_count_changes=False, workday_facets=None):
    key, kind, origin = feed.key, SOURCES[feed.key][1], feed.origin
    rows = [] if rows is None else rows
    if key == 'netflix':
        rows.extend(_netflix_listings(feed))
        return rows
    expected = None
    workday_offset = len(rows)
    oracle_offset, oracle_slots = 0, 0
    pwc_placeholders, pwc_placeholder_limit = 0, None
    pwc_placeholder_ids = set()
    slug = BOARD_SLUGS.get(key, key)
    if kind == 'abnormal_careers':
        text = feed.request('/careers/open-roles')
        decoder = json.JSONDecoder()
        chunks = []
        for marker in re.finditer(r'self\.__next_f\.push\(\[1,', text):
            value, _ = decoder.raw_decode(text[marker.end():])
            if isinstance(value, str):
                chunks.append(value)
        payload = ''.join(chunks)
        markers = list(re.finditer(r'"jobs":(?=\[\{)', payload))
        if len(markers) != 1:
            raise ValueError('Abnormal AI official listing data is missing or ambiguous')
        items, _ = decoder.raw_decode(payload[markers[0].end():])
        paths = {attrs['href'] for attrs, _ in Page(text).links
                 if re.fullmatch(r'/careers/jobs/[0-9a-f-]{36}', attrs['href'])}
        if not items or len(items) > MAX_LISTINGS:
            raise ValueError('Abnormal AI listing count is invalid')
        pending = []
        for item in items:
            identifier = item['id']
            path = '/careers/jobs/' + identifier
            if path not in paths:
                raise ValueError('Abnormal AI job is missing its official posting link')
            pending.append(job(key, identifier, item['title'], item['location'], origin + path,
                               version=item.get('updatedAt', ''), department=item.get('departmentName')))
        if len(paths) != len(pending) or len({row['external_id'] for row in pending}) != len(pending):
            raise ValueError('Abnormal AI listing coverage could not be confirmed')
        rows.extend(pending)
        return rows
    if kind == 'automattic':
        text = feed.request('/work-with-us/jobs/')
        markers = list(re.finditer(r'\bconst ghJobsData\s*=\s*', text))
        if len(markers) != 1:
            raise ValueError('Automattic official job data is missing or ambiguous')
        items = json.JSONDecoder().raw_decode(text[markers[0].end():])[0]
        if not isinstance(items, list) or len(items) > MAX_LISTINGS:
            raise ValueError('Automattic official job data is invalid')
        seen = set()
        for item in items:
            if (not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] <= 0 or
                    item['id'] in seen or item.get('type') != 'job'):
                raise ValueError('Automattic job identity is invalid or repeated')
            path = item.get('slug')
            if (not isinstance(path, str) or not re.fullmatch(r'[a-z0-9-]+', path) or
                    item.get('href') != origin + '/work-with-us/job/' + path + '/'):
                raise ValueError('Automattic job URL does not match its identity')
            description = item.get('content')
            if not isinstance(description, str) or not description.strip():
                raise ValueError('Automattic full description is missing')
            rows.append(job(key, item['id'], item.get('title'), None, item['href'],
                            version=description, description=unescape(description)))
            seen.add(item['id'])
        return rows
    if kind == 'yc':
        from backend.yc_career_source import listings
        return listings(feed, rows)
    if kind == 'yc_company':
        from backend.yc_career_source import company_listings
        return company_listings(feed, rows, slug)
    if kind in ('remote', 'atlassian', 'deel', 'shopify'):
        from backend.remote_career_sources import listings
        return listings(feed, rows)
    if kind in ('workable', 'pinpoint'):
        if kind == 'workable':
            account = WORKABLE_ACCOUNTS[key]
            payload = feed.json('/api/v1/widget/accounts/' + account, params={'details': 'true'})
            items = payload['jobs']
        else:
            payload = feed.json('/postings.json')
            items = payload['data']
        if not isinstance(items, list) or len(items) > MAX_LISTINGS:
            raise ValueError('Career board snapshot is invalid or oversized')
        if kind == 'workable':
            # Workable repeats a posting once per configured location. Merge
            # those records while retaining every location on the one job.
            consolidated = {}
            invariant_fields = ('title', 'description', 'department', 'employment_type',
                                'application_url', 'published_on')
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError('Workable career listing is invalid')
                identifier = item.get('shortcode')
                if not isinstance(identifier, str) or not identifier or len(identifier) > 300:
                    raise ValueError('Workable career identifier is invalid')
                locations = item.get('locations') or []
                if not isinstance(locations, list) or any(not isinstance(value, dict) for value in locations):
                    raise ValueError('Workable career locations are invalid')
                previous = consolidated.get(identifier)
                if previous is None:
                    consolidated[identifier] = dict(item, locations=list(locations))
                    continue
                if any(previous.get(field) != item.get(field) for field in invariant_fields):
                    raise ValueError('Workable repeated job records conflict')
                previous['locations'].extend(locations)
            items = list(consolidated.values())
        count = len(items)
        batch = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Career board listing is invalid')
            if kind == 'workable':
                identifier = item['shortcode']
                title, description = item['title'], item['description']
                location_parts = []
                locations = item.get('locations') or []
                for place in locations:
                    location_parts.append(', '.join(value.strip() for value in
                        (place.get('city'), place.get('region'), place.get('country'))
                        if isinstance(value, str) and value.strip()))
                location = '; '.join(value for value in location_parts if value) or None
                department, employment = item.get('department'), item.get('employment_type')
                url = item['application_url']
                parts = urlsplit(url) if isinstance(url, str) else None
                expected_paths = ('/j/' + quote(str(identifier), safe=''),
                                  '/j/' + quote(str(identifier), safe='') + '/apply')
                if (not isinstance(identifier, str) or not identifier or len(identifier) > 300 or
                        parts is None or parts.scheme != 'https' or parts.netloc != 'apply.workable.com' or
                        parts.path not in expected_paths):
                    raise ValueError('Workable career job URL or identifier is invalid')
            else:
                identifier = item['id']
                title, description = item['title'], item['description']
                location_value, department_value = item.get('location'), item.get('department')
                if location_value is not None and not isinstance(location_value, dict):
                    raise ValueError('Pinpoint career location is invalid')
                if department_value is not None and not isinstance(department_value, dict):
                    raise ValueError('Pinpoint career department is invalid')
                location = location_value.get('name') if location_value else None
                department = department_value.get('name') if department_value else None
                employment = item.get('employment_type_text') or item.get('employment_type')
                url = item['url']
                parts = urlsplit(url) if isinstance(url, str) else None
                public_path = item.get('path')
                if (parts is None or parts.scheme != 'https' or parts.netloc != urlsplit(origin).netloc or
                        not isinstance(public_path, str) or parts.path != public_path or
                        re.fullmatch(r'/(?:en/)?postings/[A-Za-z0-9-]{1,100}', public_path) is None):
                    raise ValueError('Pinpoint career job URL or identifier is invalid')
            if department is not None and not isinstance(department, str):
                raise ValueError('Career department is invalid')
            if not isinstance(description, str) or not description.strip():
                raise ValueError('Full career description is missing')
            row = job(key, identifier, title, location, url,
                      version=item.get('published_on') or item.get('deadline_at'),
                      description=description, department=department, employment=employment)
            raw = dict(item)
            raw.pop('description', None)
            raw.update(row['raw_json'])
            row['raw_json'] = raw
            batch.append(row)
        rows.extend(batch)
        return rows
    if kind in ('lever', 'lever_paged'):
        seen = set()
        for page_number in range(MAX_PAGES if kind == 'lever_paged' else 1):
            params = {'mode': 'json'}
            if kind == 'lever_paged':
                params.update(limit=LEVER_PAGE_SIZE, skip=page_number * LEVER_PAGE_SIZE)
                if key == 'jobgether':
                    params['location'] = 'India'
                feed.progress['page'] = page_number + 1
            items = json.loads(feed.request('/v0/postings/' + slug, params=params))
            if not isinstance(items, list) or len(items) > MAX_LISTINGS:
                raise ValueError('Career board snapshot is invalid or oversized')
            if kind == 'lever_paged':
                if len(items) > LEVER_PAGE_SIZE or len(seen) + len(items) > MAX_LISTINGS:
                    raise ValueError('Career pagination returned too many jobs')
                identifiers = [item.get('id') if isinstance(item, dict) else None for item in items]
                if any(not isinstance(identifier, str) or not identifier for identifier in identifiers):
                    raise ValueError('Career board listing is invalid')
                if len(set(identifiers)) != len(identifiers) or seen.intersection(identifiers):
                    raise ValueError('Career pagination repeated a job identifier')
                seen.update(identifiers)
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get('categories'), dict):
                    raise ValueError('Career board listing is invalid')
                sections = item.get('lists', [])
                if not isinstance(sections, list) or any(not isinstance(section, dict) for section in sections):
                    raise ValueError('Career description sections are invalid')
                parts = [item.get('description') or '']
                parts += [section.get('content') or '' for section in sections]
                parts.append(item.get('additional') or '')
                if any(not isinstance(part, str) for part in parts):
                    raise ValueError('Career description sections are invalid')
                if not any(part.strip() for part in parts):
                    if kind == 'lever_paged':
                        logging.getLogger(__name__).warning(
                            'Career posting withheld: source=%s job_id=%s reason=empty_description', key, item['id'])
                        continue
                    raise ValueError('Full career description is missing')
                row = job(key, item['id'], item['text'], item['categories'].get('location'),
                          item['hostedUrl'], description='\n'.join(parts),
                          department=item['categories'].get('team'),
                          employment=item['categories'].get('commitment'))
                rows.append(row)
            if kind == 'lever' or len(items) < LEVER_PAGE_SIZE:
                return rows
        raise ValueError('Career pagination limit reached; snapshot withheld')
    if kind in ('greenhouse', 'ashby'):
        path = ('/v1/boards/' + slug + '/jobs?content=true' if kind == 'greenhouse'
                else '/posting-api/job-board/' + slug)
        payload = feed.json(path)
        items = payload['jobs']
        if not isinstance(items, list) or len(items) > MAX_LISTINGS:
            raise ValueError('Career board snapshot is invalid or oversized')
        if kind == 'greenhouse' and total(payload['meta']['total']) != len(items):
            raise ValueError('Career board snapshot is incomplete')
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('Career board listing is invalid')
            description = item.get('content') if kind == 'greenhouse' else item.get('descriptionHtml')
            if not isinstance(description, str) or not description.strip():
                raise ValueError('Full career description is missing')
            location, department = item.get('location'), item.get('department')
            if kind == 'greenhouse':
                if location is not None and not isinstance(location, dict):
                    raise ValueError('Career board location is invalid')
                location = (location or {}).get('name')
                departments = item.get('departments', [])
                if (not isinstance(departments, list) or any(
                        not isinstance(value, dict) or not isinstance(value.get('name'), str)
                        for value in departments)):
                    raise ValueError('Career board departments are invalid')
                department = ', '.join(value['name'] for value in departments) or None
            if department is not None and (not isinstance(department, str) or len(department) > 4000):
                raise ValueError('Career board department is invalid')
            row = job(key, item['id'], item['title'], location,
                      item['absolute_url'] if kind == 'greenhouse' else item['jobUrl'],
                      description=description, department=department,
                      employment=item.get('employmentType'))
            # Keep source metadata and the full JD without duplicating its HTML.
            raw = dict(item)
            if kind == 'greenhouse':
                raw.pop('content')
            raw.update(row['raw_json'])
            row['raw_json'] = raw
            rows.append(row)
        return rows
    if kind == 'morgan':
        # The verified public result-set feed serves students and graduates.
        for opportunity in ('sg',):
            payload = feed.json('/web/career_services/webapp/service/careerservice/resultset.json',
                                params=dict(opportunity=opportunity, lang='en'))
            items = payload['resultSet']
            if not isinstance(items, list) or len(items) != total(payload['totalResults']):
                raise ValueError('Morgan Stanley snapshot is incomplete')
            for item in items:
                rows.append(job(key, opportunity + '-' + str(item['jobNumber']), item['jobTitle'], item.get('location'),
                                item['url'], description=item.get('jobDescription'), department=item.get('businessArea'),
                                employment=item.get('employmentType')))
        return rows
    if kind == 'bamboohr':
        items = feed.json('/careers/list')['result']
        if not isinstance(items, list) or len(items) > MAX_LISTINGS:
            raise ValueError('Invalid BambooHR listings')
        for item in items:
            identifier = item['id']
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,20}', identifier):
                raise ValueError('Invalid BambooHR posting identifier')
            place = item['atsLocation']
            location = ', '.join(place[field] for field in ('city', 'state', 'country') if place.get(field))
            rows.append(job(key, identifier, item['jobOpeningName'], location or None,
                            origin + '/careers/' + identifier, department=item.get('departmentLabel'),
                            employment=item.get('employmentStatusLabel')))
        return rows
    if kind == 'trakstar':
        page = Page(feed.request('/'))
        for attrs, label in page.links:
            path = attrs.get('href', '')
            match = re.fullmatch(r'/jobs/(fk[0-9a-z]{4,20})/', path)
            if match is None:
                continue
            fields = [part.strip() for part in label.splitlines() if part.strip()]
            if not fields:
                raise ValueError('Trakstar listing is missing a title')
            employment = next((part for part in fields[1:] if part in ('Full-time', 'Part-time', 'Internship')), None)
            location = None
            if len(fields) >= 4 and fields[1].endswith(',') and fields[2].endswith(','):
                location = ' '.join(fields[1:4])
            rows.append(job(key, match[1], fields[0], location, origin + path, employment=employment))
        if not rows:
            raise ValueError('Trakstar board returned no recognized postings')
        return rows
    if kind == 'icici':
        from backend.pipeline_skeleton import _clean_description
        page = Page(feed.request('/CareerApplicant/Career/Home/'))
        scripts = [attrs['src'] for attrs in page.attributes if isinstance(attrs.get('src'), str)
                   and re.fullmatch(r'/CareerApplicant/static/js/main\.[0-9a-f]{8}\.chunk\.js', attrs['src'])]
        if len(scripts) != 1:
            raise ValueError('ICICI public careers client is missing or ambiguous')
        transport = icici_public_transport(feed.request(scripts[0]))
        payload = feed.json('/CareerApplicantApi/Career/getFeaturedJobs/1')
        items = icici_public_data(payload, transport)
        if type(payload.get('No Of Records')) is not int or total(payload['No Of Records']) != len(items):
            raise ValueError('ICICI public listing count is inconsistent')
        seen = set()
        # This anonymous endpoint advertises featured jobs, not a full inventory.
        # Preserve valid observations without ever claiming complete coverage.
        feed.progress['coverage_incomplete'] = True
        for index, item in enumerate(items):
            identifier = item.get('JobID')
            if (not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,20}', identifier)
                    or item.get('f_jobId') != identifier or identifier in seen
                    or type(item.get('f_isDelete')) is not int or item['f_isDelete'] not in (0, 1)):
                raise ValueError('ICICI public posting identity is invalid')
            seen.add(identifier)
            if item['f_isDelete'] == 1:
                continue
            feed.progress.update(page=index + 1, expected=len(items), batch_rows=1)
            detail = icici_public_data(feed.json('/CareerApplicantApi/Career/getSingleJob/1/' + identifier), transport)
            if (len(detail) != 1 or detail[0].get('JobID') != identifier
                    or detail[0].get('f_jobId') != identifier or detail[0].get('JobTitle') != item.get('JobTitle')
                    or detail[0].get('f_isDelete') != 0):
                raise ValueError('ICICI public detail identity changed')
            detail = detail[0]
            standard, custom = detail.get('JD'), detail.get('f_description')
            if not isinstance(standard, str) or len(standard) > MAX_DESCRIPTION:
                raise ValueError('ICICI standard description is invalid or oversized')
            description = _clean_description(standard, html=True)
            if custom is not None:
                if not isinstance(custom, str) or len(custom) > MAX_DESCRIPTION * 3:
                    raise ValueError('ICICI custom description is invalid or oversized')
                if custom.startswith('base64;'):
                    try:
                        custom = base64.b64decode(custom.removeprefix('base64;'), validate=True).decode('utf-8')
                    except (ValueError, UnicodeError) as error:
                        raise ValueError('ICICI custom description encoding is invalid') from error
                extra = _clean_description(unquote(custom), html=True)
                if extra and extra != description:
                    description += '\n\n' + extra
            if not description.strip() or len(description) > MAX_DESCRIPTION:
                raise ValueError('ICICI full description is missing or oversized')
            rows.append(job(key, identifier, detail['JobTitle'], detail.get('Location'),
                            origin + '/CareerApplicant/Career/job-details/' + identifier,
                            version=detail.get('f_createdDate'), description='<pre>' + escape(description) + '</pre>',
                            department=detail.get('Department')))
        return rows
    if kind == 'futuresfirst':
        from backend.pipeline_skeleton import _clean_description
        seen, expected, page = set(), None, 1
        while True:
            payload = feed.json('https://insight.futuresfirst.com/ats/sampleapi.php',
                                params=dict(request='joblisting', currentpage=page, jobsperpage=100, country='All'))
            meta, items = payload.get('meta'), payload.get('data')
            if not isinstance(meta, dict) or not isinstance(items, list):
                raise ValueError('Futures First listing response is invalid')
            count, pagination = total(meta.get('total_jobs')), meta.get('pagination')
            if (not isinstance(pagination, dict) or pagination.get('current_page') != page
                    or pagination.get('jobs_per_page') != 100):
                raise ValueError('Futures First pagination is invalid')
            if expected is None:
                expected = count
            if count != expected or len(items) > 100 or not items and len(seen) != expected:
                raise ValueError('Futures First listing coverage changed')
            feed.progress.update(page=page, expected=expected, batch_rows=len(items))
            for item in items:
                identifier = item.get('job_id') if isinstance(item, dict) else None
                if not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,20}', identifier) or identifier in seen:
                    raise ValueError('Futures First listing identifier is invalid or duplicated')
                seen.add(identifier)
                if len(seen) > expected:
                    raise ValueError('Futures First listing exceeds its advertised count')
                path = '/job-details/?job_id=' + identifier
                text = feed.request(path)
                headings = re.findall(r'<h1\b[^>]*>(.*?)</h1>', text, re.S | re.I)
                if len(headings) != 1 or unescape(headings[0]).strip() != item.get('job_title'):
                    raise ValueError('Futures First posting identity changed')
                description = ''.join(Description(text, job_class='aboutCard').parts).strip()
                if not description or len(description) > MAX_DESCRIPTION or not _clean_description(description, html=True):
                    raise ValueError('Futures First full description is missing or oversized')
                rows.append(job(key, identifier, item['job_title'], item.get('location'), origin + path,
                                version=item.get('post_date'), description=description))
            next_page = pagination.get('next_page')
            if next_page is None:
                if len(seen) != expected or pagination.get('total_pages') != page:
                    raise ValueError('Futures First listing ended before its advertised count')
                return rows
            if type(next_page) is not int or next_page != page + 1 or page >= MAX_PAGES:
                raise ValueError('Futures First next page is invalid')
            page = next_page
    if kind == 'meta_sitemap':
        try:
            sitemap = ElementTree.fromstring(feed.request('/jobsearch/sitemap.xml'))
        except ElementTree.ParseError as error:
            raise ValueError('Meta listing sitemap could not be parsed') from error
        if sitemap.tag.rsplit('}', 1)[-1] != 'urlset':
            raise ValueError('Meta listing sitemap is invalid')
        paths = [node.text for node in sitemap.iter() if node.tag.rsplit('}', 1)[-1] == 'loc']
        if len(paths) > MAX_LISTINGS or len(set(paths)) != len(paths):
            raise ValueError('Meta listing sitemap is oversized or contains duplicates')
        def read_posting(feed,path):
            if not isinstance(path, str):
                raise ValueError('Meta listing URL is missing')
            match = re.fullmatch(re.escape(origin) + r'/profile/job_details/([0-9]{1,20})/', path)
            if match is None:
                raise ValueError('Meta listing URL is invalid')
            text = feed.request(path)
            page = Page(text)
            canonical = [attrs.get('href') for attrs in page.attributes if attrs.get('rel') == 'canonical']
            posting = structured_job(text)
            employer, identifier = posting.get('hiringOrganization'), posting.get('identifier')
            if (canonical != [path] or not isinstance(employer, dict) or employer.get('name') != 'Meta'
                    or not isinstance(identifier, dict) or identifier.get('name') != 'Meta'
                    or not isinstance(identifier.get('value'), str)
                    or not re.fullmatch(r'[A-Za-z0-9]{1,100}', identifier['value'])):
                raise ValueError('Meta posting identity changed')
            sections = [posting.get(key) for key in ('description', 'responsibilities', 'qualifications')]
            if any(not isinstance(value, str) or not value.strip() for value in sections):
                raise ValueError('Meta full description is incomplete')
            description = '\n'.join(sections)
            if len(description) > MAX_DESCRIPTION:
                raise ValueError('Meta full description exceeds its size limit')
            places = posting.get('jobLocation')
            if not isinstance(places, list) or len(places) > 50:
                raise ValueError('Meta posting locations are invalid')
            locations = []
            for place in places:
                address = place.get('address') if isinstance(place, dict) else None
                if not isinstance(address, dict):
                    raise ValueError('Meta posting address is invalid')
                parts = [address.get(key) for key in ('addressLocality', 'addressRegion', 'addressCountry')]
                if any(value is not None and (not isinstance(value, str) or len(value) > 1000) for value in parts):
                    raise ValueError('Meta posting address fields are invalid')
                locations.append(', '.join(value for value in parts if value))
            if posting.get('jobLocationType') == 'TELECOMMUTE':
                locations.insert(0, 'Remote')
            return job(key, match[1], posting.get('title'), '; '.join(locations) or None, path,
                            version=posting.get('datePosted'), description=description,
                            employment=posting.get('employmentType'))

        if not allow_count_changes:
            for path in paths:
                rows.append(read_posting(feed,path))
            return rows

        # A stale sitemap link must not starve later jobs. Each reader owns
        # a distinct HTTP session and at most one outstanding request.
        with closing(Feed(key,feed.deadline,stop=feed.stop)) as second, ThreadPoolExecutor(max_workers=2) as pool:
            for offset in range(0,len(paths),2):
                feed.check_stopped()
                # Feed.request requires a full second to start another read.
                if feed.deadline - time.monotonic() < 1:
                    feed.progress['coverage_incomplete']=True
                    break
                pair=zip((feed,second),paths[offset:offset+2])
                futures=[pool.submit(read_posting,reader,path) for reader,path in pair]
                for index,future in enumerate(futures,offset+1):
                    feed.progress.update(page=index,expected=len(paths),batch_rows=1)
                    try:
                        rows.append(future.result())
                    except (ValueError,KeyError,TypeError,requests.HTTPError) as error:
                        if isinstance(error,requests.HTTPError) and (error.response is None or
                                error.response.status_code not in (404,410)):
                            raise
                        feed.progress['coverage_incomplete']=True
                        logging.getLogger(__name__).warning('Meta posting deferred: index=%d error=%s',
                                                           index,type(error).__name__)
        if paths and not rows:
            raise ValueError('No valid Meta job observations')
        return rows
    if kind == 'sitemap':
        page = Page(feed.request('/job-details-sitemap'))
        paths = sorted({attrs['href'].split('?')[0] for attrs, _ in page.links if '/job-details/' in attrs['href']})
        if not paths or len(paths) > MAX_LISTINGS:
            raise ValueError('Publicis Sapient listing sitemap is unavailable')
        for path in paths:
            slug = urlsplit(path).path.rsplit('/', 1)[-1]
            # The slug is an identifier, not a replacement for the full description.
            rows.append(job(key, slug, slug.replace('-', ' '), None, urljoin(origin, path)))
        return rows
    for page_number in range(MAX_PAGES):
        feed.progress.update(page=page_number + 1, expected=expected, advertised=None, batch_rows=None)
        if kind == 'workday':
            tenant, site = WORKDAY[key]
            path = f'/wday/cxs/{tenant}/{site}/jobs'
            query = dict(appliedFacets=workday_facets or {}, limit=20, offset=workday_offset,
                         searchText='Paradox' if key == 'paradox' else '')
            payload = feed.json(path, data=query)
            if key == 'salesforce' and isinstance(payload, dict) and 'jobPostings' not in payload:
                # Workday intermittently omits the listings. Re-read the same
                # search page once before advancing or accepting any rows.
                payload = feed.json(path, data=query)
            count, items = total(payload['total']), payload['jobPostings']
            feed.progress['advertised'] = count
            if key == 'salesforce' and workday_facets is None and not workday_offset and count > 20:
                # Salesforce's unfiltered ranking repeats IDs between pages.
                # Its official, disjoint job categories provide smaller inventories;
                # require every category and the final global count to reconcile.
                facets = payload.get('facets')
                if not isinstance(facets, list):
                    raise ValueError('Salesforce category inventory is unavailable')
                categories = [facet for facet in facets if isinstance(facet, dict) and
                              facet.get('facetParameter') == 'jobFamilyGroup']
                values = categories[0].get('values') if len(categories) == 1 else None
                if (not isinstance(values, list) or not 1 <= len(values) <= MAX_PAGES or
                        any(not isinstance(value, dict) or not isinstance(value.get('id'), str) or
                            not re.fullmatch(r'[A-Za-z0-9_-]{1,150}', value['id']) or
                            type(value.get('count')) is not int or not 0 <= value['count'] <= MAX_LISTINGS
                            for value in values) or
                        len({value['id'] for value in values}) != len(values) or
                        sum(value['count'] for value in values) != count):
                    raise ValueError('Salesforce category counts do not reconcile')
                for value in values:
                    from backend.job_ingestion import deduplicate
                    category_rows = []
                    for category_pass in range(2):
                        observations = []
                        _listings(feed, observations, allow_count_changes=allow_count_changes,
                                  workday_facets={'jobFamilyGroup': [value['id']]})
                        if len(observations) != value['count']:
                            if not allow_count_changes:
                                raise ValueError('Salesforce category count changed during fetching')
                            feed.progress['coverage_incomplete'] = True
                        category_rows = deduplicate(category_rows + observations,
                                                    'observed' if allow_count_changes else 'snapshot')
                        if len(category_rows) >= value['count']:
                            break
                        logging.getLogger(__name__).warning(
                            'Salesforce category reconciliation: category=%s expected=%s distinct=%s pass=%s',
                            value['id'], value['count'], len(category_rows), category_pass + 1)
                    if len(category_rows) != value['count']:
                        if not allow_count_changes:
                            raise ValueError('Salesforce category coverage is incomplete')
                        feed.progress['coverage_incomplete'] = True
                    rows.extend(category_rows)
                final = feed.json(path, data=query)
                if (total(final['total']) != count or len(rows) != count or
                        len({row['external_id'] for row in rows}) != count):
                    if not allow_count_changes:
                        raise ValueError('Salesforce category inventory changed during fetching')
                    feed.progress['coverage_incomplete'] = True
                if feed.progress.get('coverage_incomplete'):
                    logging.getLogger(__name__).warning('Salesforce validated category observations retained without complete coverage')
                return rows
            # Workday computes total only at offset zero. Subsequent pages
            # legitimately return total=0 alongside their jobPostings.
            if workday_offset and count == 0:
                count = expected
            batch = []
            for item in items:
                if (key == 'salesforce' and allow_count_changes and isinstance(item, dict) and
                        set(item) == {'bulletFields'} and isinstance(item['bulletFields'], list) and
                        len(item['bulletFields']) == 1 and isinstance(item['bulletFields'][0], str) and
                        re.fullmatch(r'JR[0-9]{1,20}(?:-[0-9]{1,10})?', item['bulletFields'][0])):
                    feed.progress['coverage_incomplete'] = True
                    logging.getLogger(__name__).warning('Salesforce nameless public listing withheld: page=%s', page_number + 1)
                    continue
                if (key in ('pwc', 'bofa') and isinstance(item, dict) and set(item) == {'bulletFields'} and
                        isinstance(item['bulletFields'], list) and len(item['bulletFields']) == 1 and
                        isinstance(item['bulletFields'][0], str) and
                        re.fullmatch(r'[0-9]{1,20}WD' if key == 'pwc' else r'[0-9]{1,20}', item['bulletFields'][0])):
                    if item['bulletFields'][0] in pwc_placeholder_ids:
                        raise ValueError('PwC repeated an unavailable listing during pagination')
                    pwc_placeholder_ids.add(item['bulletFields'][0])
                    # Workday exposes unpublished slots in its count and public sitemap.
                    # Require independent source evidence before excluding a nameless slot.
                    if pwc_placeholder_limit is None:
                        try:
                            sitemap = ElementTree.fromstring(feed.request('/' + site + '/siteMap.xml'))
                        except ElementTree.ParseError as error:
                            raise ValueError('PwC official sitemap is invalid') from error
                        urls = [entry.text for entry in sitemap.iter() if entry.tag == '{http://www.sitemaps.org/schemas/sitemap/0.9}loc']
                        pwc_placeholder_limit = sum(isinstance(url, str) and
                                                    url.casefold() == (origin + '/' + site + 'null').casefold()
                                                    for url in urls)
                        if not pwc_placeholder_limit or len(urls) != count and not allow_count_changes:
                            raise ValueError('PwC unavailable listing is not confirmed by its official sitemap')
                        if len(urls) != count:
                            feed.progress['coverage_incomplete'] = True
                    pwc_placeholders += 1
                    if pwc_placeholders > pwc_placeholder_limit:
                        raise ValueError('PwC unavailable listing count exceeds official sitemap evidence')
                    logging.getLogger(__name__).warning('Workday unavailable public listing excluded: source=%s page=%s count=%s',
                                                       key, page_number + 1, pwc_placeholders)
                    continue
                if not isinstance(item, dict) or 'externalPath' not in item or 'title' not in item:
                    raise ValueError('Workday listing has no public identity')
                path = item['externalPath']
                if not isinstance(path, str) or not path.startswith('/job/') or '_' not in path:
                    raise ValueError('Workday job path is invalid')
                location = item.get('locationsText')
                if isinstance(location, str) and re.fullmatch(r'\d+ Locations', location, re.I):
                    location = None  # Resolve the actual locations from the detail response.
                batch.append(job(key, path.rsplit('_', 1)[1], item['title'], location,
                                 origin + '/en-US/' + site + path, employment=item.get('timeType')))
            workday_offset += len(items)
        elif kind == 'google':
            # Default relevance ordering repeats jobs across result pages even
            # when the advertised count is stable. Use the official date order.
            text = feed.request('/about/careers/applications/jobs/results/',
                                params=dict(page=page_number + 1, sort_by='date'))
            match = re.search(r'<span class="SWhIm">([\d,]+)</span>\s*jobs matched', text)
            if match is None:
                raise ValueError('Google career result count is unavailable')
            count = total(int(match[1].replace(',', '')))
            feed.progress['advertised'] = count
            items = google_cards(text)
            batch = [job(key, identifier, title, location, url)
                     for identifier, title, location, url, _ in items]
        elif kind == 'apple':
            payload = apple_data(feed.request('/en-us/search', params=dict(location='india-INDC', page=page_number + 1)), 'search')
            locations = payload['filters']['locations']
            if (not isinstance(locations, list) or len(locations) != 1 or
                    not isinstance(locations[0], dict) or locations[0].get('id') != 'postLocation-INDC'):
                raise ValueError('Apple career feed did not apply its India filter')
            count, items = total(payload['totalRecords']), payload['searchResults']
            batch = []
            for item in items:
                identifier, slug = item['reqId'], item['transformedPostingTitle']
                if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9-]+', identifier) or
                        not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9-]+', slug)):
                    raise ValueError('Apple career identifier is invalid')
                batch.append(job(key, identifier, item['postingTitle'], apple_location(item),
                                 origin + '/en-us/details/' + identifier.removeprefix('PIPE-') + '/' + slug,
                                 version=[item.get('postDateInGMT'), item.get('jobSummary')]))
        elif kind == 'pcsx':
            payload = feed.json('/api/pcsx/search', params=dict(
                domain='microsoft.com', query='', location='', start=len(rows)))
            if payload.get('status') != 200 or payload.get('error') != {'message': '', 'body': ''}:
                raise ValueError('Microsoft career search reported an error')
            data = payload['data']
            count, items = total(data['count']), data['positions']
            batch = []
            for item in items:
                identifier = item['id']
                if type(identifier) is not int or identifier <= 0:
                    raise ValueError('Microsoft career identifier is invalid')
                path = '/careers/job/' + str(identifier)
                if item['positionUrl'] != path:
                    raise ValueError('Microsoft career URL does not match its identifier')
                locations = item['locations']
                if not isinstance(locations, list) or any(not isinstance(place, str) for place in locations):
                    raise ValueError('Microsoft career locations are invalid')
                batch.append(job(key, identifier, item['name'], '; '.join(locations) or None,
                                 origin + path, version=item.get('postedTs'), department=item.get('department')))
        elif kind == 'eightfold':
            domain = {'hsbc': 'hsbc.com', 'netflix': 'netflix.com', 'symetra': 'symetra.com'}[key]
            payload = feed.json('/api/apply/v2/jobs', params=dict(domain=domain, start=len(rows), num=10))
            count, items = total(payload['count']), payload['positions']
            batch = []
            for item in items:
                identifier = item['id']
                if type(identifier) is not int or identifier <= 0:
                    raise ValueError('Netflix career identifier is invalid')
                locations = item['locations']
                if not isinstance(locations, list) or any(not isinstance(place, str) for place in locations):
                    raise ValueError('Netflix career locations are invalid')
                batch.append(job(key, identifier, item['name'], '; '.join(locations) or None,
                                 origin + '/careers/job/' + str(identifier), version=item.get('t_update'),
                                 department=item.get('department')))
        elif kind == 'amazon':
            payload = feed.json('/en/search.json', params=dict(offset=len(rows), result_limit=100, sort='recent',
                                                              **{'normalized_country_code[]': 'IND'}))
            if payload.get('error'):
                raise ValueError('Amazon career feed reported an error')
            count, items = total(payload['hits']), payload['jobs']
            batch = []
            for item in items:
                identifier = item['id_icims']
                path = item['job_path']
                # Amazon also publishes customer-service listings with SF-prefixed IDs.
                if (not isinstance(identifier, str) or not re.fullmatch(r'(?:SF)?[0-9]+', identifier) or
                        not isinstance(path, str) or not path.startswith('/en/jobs/' + identifier + '/') or
                        item.get('country_code') != 'IND'):
                    raise ValueError('Amazon career identity or location is invalid')
                description = item['description']
                qualifications = item['basic_qualifications']
                preferred = item.get('preferred_qualifications') or ''
                if any(not isinstance(value, str) for value in (description, qualifications, preferred)) or not description.strip() or not qualifications.strip():
                    raise ValueError('Amazon full description or qualifications are unavailable')
                description += '\n<h3>Basic qualifications</h3>\n' + qualifications + '\n<h3>Preferred qualifications</h3>\n' + preferred
                batch.append(job(key, identifier, item['title'], item.get('location'), origin + path,
                                 version=description, description=description, department=item.get('job_category'),
                                 employment=item.get('job_schedule_type')))
        elif kind == 'jibe':
            payload = feed.json('/api/jobs', params=dict(page=page_number + 1, limit=100))
            count, items = total(payload['totalCount']), payload['jobs']
            batch = []
            for record in items:
                item = record['data']
                identifier = item['slug']
                if not isinstance(identifier, str) or not identifier.isascii() or not identifier.isdigit():
                    raise ValueError('Career listing identifier is invalid')
                if item.get('language') != 'en-us':
                    raise ValueError('Career listing language is unsupported')
                batch.append(job(key, identifier, item['title'], item.get('full_location'),
                                 origin + '/jobs/' + identifier + '?lang=en-us',
                                 version=[item.get('update_date'), item.get('description')],
                                 department=item.get('department') or None,
                                 employment=item.get('employment_type')))
        elif kind == 'oracle':
            site = ORACLE[key]
            payload = feed.json('/hcmRestApi/resources/latest/recruitingCEJobRequisitions', params={
                'onlyData': 'true', 'expand': 'requisitionList',
                'finder': f'findReqs;siteNumber={site},limit=100,offset={oracle_offset}'})['items'][0]
            count, items = total(payload['TotalJobsCount']), payload['requisitionList']
            batch = []
            for item in items:
                identifier = str(item['Id'])
                if key == 'jpmorgan' and re.fullmatch(r'[0-9]{1,20}_[0-9]{1,20}_ORA_DELETED', identifier):
                    feed.progress['coverage_incomplete'] = True
                    logging.getLogger(__name__).warning('Oracle deleted source record withheld: source=%s page=%s', key, page_number + 1)
                    continue
                if not re.fullmatch(r'[0-9]{1,20}', identifier):
                    raise ValueError('Oracle public job identity is invalid')
                batch.append(job(key, identifier, item['Title'], item.get('PrimaryLocation'),
                                 f'{origin}/hcmUI/CandidateExperience/en/sites/{site}/job/{identifier}',
                                 version=item.get('PostedDate'), employment=item.get('JobSchedule')))
            oracle_offset += len(items)
            oracle_slots += len(items)
        elif kind == 'smartrecruiters':
            payload = feed.json('/v1/companies/NielsenIQ/postings',
                                params=dict(country='in', limit=50, offset=len(rows)))
            count, items = total(payload['totalFound']), payload['content']
            batch = []
            for item in items:
                identifier = item['id']
                if not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,30}', identifier):
                    raise ValueError('Invalid SmartRecruiters posting identifier')
                if item['company']['identifier'] != 'NielsenIQ' or item['location']['country'] != 'in':
                    raise ValueError('SmartRecruiters posting does not match the employer or market')
                batch.append(job(key, identifier, item['name'], item['location']['fullLocation'],
                                 'https://jobs.smartrecruiters.com/NielsenIQ/' + identifier,
                                 version=item['releasedDate'], employment=(item.get('typeOfEmployment') or {}).get('label')))
        elif kind == 'sap':
            payload = feed.json('/services/recruiting/v1/jobs', data=dict(
                keywords='', locale='en_US', location='', pageNumber=page_number, sortBy='date'))
            count, items = total(payload['totalJobs']), payload['jobSearchResult']
            batch = []
            for record in items:
                item = record['response']
                locations = item.get('jobLocationShort') or []
                location = '; '.join(re.sub('<[^>]*>', '', unescape(value)) for value in locations)
                title = item['unifiedStandardTitle']
                batch.append(job(key, item['id'], title, location,
                                 origin + '/job/' + quote(title, safe='') + '/' + str(item['id']) + '-en_US',
                                 version=[item.get('unifiedStandardStart'), item.get('unifiedStandardEnd')]))
        elif kind == 'phenom':
            prefix = '/us/en' if key in ('circle', 'hpe') else '/in/en'
            label = SOURCES[key][0]
            text = feed.request(prefix + '/search-results', params=dict(**{'from': len(rows)}, s=1))
            match = re.search(r'phApp.ddo\s*=\s*', text)
            if match is None:
                raise ValueError(label + ' search data is unavailable')
            payload = json.JSONDecoder().raw_decode(text[match.end():])[0]['eagerLoadRefineSearch']
            count, items = total(payload['totalHits']), payload['data']['jobs']
            batch = [job(key, item['jobId'], item['title'], item.get('cityStateCountry'),
                         origin + prefix + '/job/' + item['jobSeqNo'] + '/' + quote(item['title'].replace(' ', '-'), safe='-'),
                         version=item.get('postedDate'), department=item.get('category'), employment=item.get('type')) for item in items]
        elif kind in ('saphtml', 'talentbrew'):
            path = ('/Nomura/go/Career-Opportunities-India/9050900/' + (str(len(rows)) + '/' if rows else '')
                    if kind == 'saphtml' else '/search-jobs')
            text = feed.request(path, params={'p': page_number + 1} if kind == 'talentbrew' else None)
            page = Page(text, scope_id='search-results-list' if kind == 'talentbrew' else None)
            if kind == 'talentbrew':
                counts = [a['data-total-job-results'] for a in page.attributes if 'data-total-job-results' in a]
                if not counts:
                    raise ValueError('Barclays pagination is unavailable')
                count = total(int(counts[0]))
                links = [(a['href'], title, a['data-job-id']) for a, title in page.links if 'data-job-id' in a]
            else:
                match = re.search(r'Results \d+ to \d+ of ([\d,]+)', text)
                if match is None:
                    raise ValueError('Nomura pagination is unavailable')
                count = total(int(match[1].replace(',', '')))
                links = []
                for row_text in re.findall(r'<tr\s+class="data-row"[^>]*>(.*?)</tr>', text, re.S):
                    row_links = [(a['href'], title) for a, title in Page(row_text).links
                                 if 'jobTitle-link' in a.get('class', '').split()]
                    if not row_links:
                        raise ValueError('Nomura listing row is malformed')
                    path, title = row_links[0]
                    match = re.search(r'<span\s+class="jobLocation"[^>]*>(.*?)</span>', row_text, re.S)
                    location = re.sub(r'<[^>]*>', '', unescape(match[1])).strip() if match else None
                    links.append((path, title, path.strip('/').rsplit('/', 1)[-1], location))
            items = links
            batch = [job(key, entry[2], entry[1], entry[3] if len(entry) == 4 else None,
                         urljoin(origin, entry[0])) for entry in links]
        else:
            raise ValueError('Unsupported career connector')
        feed.progress['batch_rows'] = len(batch)
        if not isinstance(items, list):
            raise ValueError('Career listing count changed; snapshot withheld')
        if expected is not None and expected != count:
            if not allow_count_changes:
                raise ValueError('Career listing count changed; snapshot withheld')
            feed.progress['coverage_incomplete'] = True
            logging.getLogger(__name__).warning('Observed source count changed; continuing without complete coverage: '
                                               'source=%s previous=%s current=%s', key, expected, count)
        expected = count
        received = (workday_offset if kind == 'workday' else oracle_slots if kind == 'oracle'
                    else len(rows) + len(batch))
        if not batch and not (kind in ('workday', 'oracle') and items) and received != expected:
            raise ValueError('Career pagination ended before the advertised count')
        rows.extend(batch)
        if received == expected:
            if pwc_placeholder_limit is not None and pwc_placeholders != pwc_placeholder_limit:
                raise ValueError('PwC unavailable listing count changed during pagination')
            return rows
        if received > expected:
            raise ValueError('Career pagination returned too many jobs')
    raise ValueError('Career pagination limit reached; snapshot withheld')


class CareerJobUnavailable(ValueError):
    """The official career source independently confirmed a posting is unavailable."""

    def __init__(self, message, *, reason='pwc_detail_403_search_empty'):
        super().__init__(message)
        self.reason = reason


class CareerDescriptionIncomplete(ValueError):
    """The source has not supplied all required description sections."""


class GoogleJobUnavailable(CareerJobUnavailable):
    """An identity-checked Google page explicitly reports a missing posting."""

    def __init__(self, message):
        super().__init__(message, reason='google_detail_job_not_found')


def validate_google_description(description):
    """Require substantive selected-job sections, including cached descriptions."""
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
        raise CareerDescriptionIncomplete('Google full description is incomplete')
    headings = list(re.finditer(r'<h[1-6]\b[^>]*>\s*(Minimum qualifications:|About the job|Responsibilities)\s*</h[1-6]>', description, re.I))
    if {match.group(1).casefold() for match in headings} != {'minimum qualifications:', 'about the job', 'responsibilities'}:
        raise CareerDescriptionIncomplete('Google full description is incomplete')
    for match in headings:
        next_heading = re.search(r'<h[1-6]\b', description[match.end():], re.I)
        end = match.end() + next_heading.start() if next_heading else len(description)
        text = unescape(re.sub(r'<[^>]*>', ' ', description[match.end():end])).strip()
        if not text:
            raise CareerDescriptionIncomplete('Google full description is incomplete')


def prepare_job(job_row, deadline=None):
    """Retrieve a full description only for a candidate actually being scored."""
    result = dict(job_row)
    raw = json.loads(result['raw_json'] or '{}')
    if not isinstance(raw, dict):
        raise ValueError('Stored career data must be an object')
    key = raw.get('career_source')
    if key is not None and not isinstance(key, str):
        raise ValueError('Stored career source is invalid')
    if 'catalog_board_url' in raw or 'catalog_platform' in raw:
        if key is not None:
            raise ValueError('Catalog metadata cannot use another career source')
        from backend import catalog_sources
        prepared=catalog_sources.prepare_job(dict(platform=raw.get('catalog_platform'),url=raw.get('catalog_board_url')),
            dict(result,raw_json=raw),deadline if deadline is not None else time.monotonic()+30)
        return dict(prepared,raw_json=json.dumps(prepared['raw_json']))
    if key == 'google' and raw.get('descriptionHtml'):
        validate_google_description(raw['descriptionHtml'])
    if key is None or raw.get('descriptionHtml'):
        return result
    feed = Feed(key, deadline if deadline is not None else time.monotonic() + 30)
    try:
        kind = SOURCES[key][1]
        if kind in ('remote', 'atlassian', 'deel', 'shopify'):
            from backend.remote_career_sources import detail
            title, location, description, employment = detail(feed, result)
        elif kind == 'smartrecruiters':
            identifier = result['external_id']
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,30}', identifier):
                raise ValueError('Invalid SmartRecruiters posting identifier')
            detail = feed.json('/v1/companies/NielsenIQ/postings/' + identifier)
            if detail['id'] != identifier or detail['company']['identifier'] != 'NielsenIQ':
                raise ValueError('SmartRecruiters posting identity changed')
            title, location = detail['name'], detail['location']['fullLocation']
            sections = detail['jobAd']['sections']
            description = sections['jobDescription']['text']
            if not isinstance(description, str) or not description.strip():
                raise ValueError('Full career description is missing')
            for section in ('qualifications', 'additionalInformation'):
                extra = sections.get(section, {}).get('text')
                if isinstance(extra, str) and extra.strip():
                    description += '<br>' + extra
            employment = (detail.get('typeOfEmployment') or {}).get('label')
        elif kind == 'google':
            text = feed.request(result['url'])
            canonical = [attrs.get('href') for attrs in Page(text).attributes if attrs.get('rel') == 'canonical']
            page_title = re.search(r'<title>(.*?)</title>', text, re.S)
            descriptions = GoogleResultCards(text, detail=True).fragments
            if (canonical != [result['url']] or page_title is None or
                    not urlsplit(result['url']).path.rstrip('/').rsplit('/', 1)[-1].startswith(result['external_id'] + '-')):
                raise ValueError('Google career detail identity changed')
            if not descriptions and re.search(r'<h2\b[^>]*>\s*Job not found\.\s*</h2>', text, re.I):
                raise GoogleJobUnavailable('Google posting is no longer available')
            if len(descriptions) != 1:
                raise CareerDescriptionIncomplete('Google selected description is missing or ambiguous')
            title = unescape(page_title[1]).removesuffix(' — Google Careers')
            location, description = result.get('location'), descriptions[0]
            validate_google_description(description)
            employment = raw.get('employmentType')
        elif kind == 'apple':
            prefix = feed.origin + '/en-us/details/' + result['external_id'].removeprefix('PIPE-') + '/'
            if not result['url'].startswith(prefix):
                raise ValueError('Apple career detail identity is invalid')
            detail = apple_data(feed.request(result['url']), 'jobDetails')['jobsData']
            if detail['reqId'] != result['external_id']:
                raise ValueError('Apple career detail identity changed')
            if not isinstance(detail.get('description'), str) or not detail['description'].strip():
                raise ValueError('Apple full description is unavailable')
            parts = [detail.get(field) or '' for field in ('jobSummary', 'description', 'minimumQualifications', 'preferredQualifications')]
            if any(not isinstance(part, str) for part in parts):
                raise ValueError('Apple description sections are invalid')
            description = '\n'.join(parts)
            title, location = detail['postingTitle'], apple_location(detail)
            # Apple's jobType identifies retail/corporate roles, not employment type.
            employment = raw.get('employmentType')
        elif kind == 'pcsx':
            expected_url = feed.origin + '/careers/job/' + result['external_id']
            if result['url'] != expected_url or not result['external_id'].isascii() or not result['external_id'].isdigit():
                raise ValueError('Microsoft career detail identity is invalid')
            detail = structured_job(feed.request(expected_url))
            if detail.get('url') != expected_url:
                raise ValueError('Microsoft career detail identity changed')
            description, title = detail['description'], detail['title']
            location = result.get('location')
            employment = detail.get('employmentType')
        elif kind == 'phenom':
            prefix = '/us/en' if key in ('circle', 'hpe') else '/in/en'
            label = SOURCES[key][0]
            text = feed.request(result['url'])
            match = re.search(r'phApp\.ddo\s*=\s*', text)
            if match is None:
                raise ValueError(label + ' job detail data is unavailable')
            payload = json.JSONDecoder().raw_decode(text[match.end():])[0]
            detail = payload.get('jobDetail') if isinstance(payload, dict) else None
            if (not isinstance(detail, dict) or type(detail.get('status')) is not int or detail['status'] != 200 or
                    type(detail.get('hits')) is not int or detail['hits'] != 1 or
                    type(detail.get('totalHits')) is not int or detail['totalHits'] != 1 or
                    not isinstance(detail.get('data'), dict) or
                    not isinstance(detail['data'].get('job'), dict)):
                raise ValueError(label + ' job detail is unavailable or ambiguous')
            posting = detail['data']['job']
            sequence, title = posting.get('jobSeqNo'), posting.get('title')
            if (posting.get('jobId') != result['external_id'] or
                    not isinstance(sequence, str) or not sequence.isascii() or
                    not sequence.isalnum() or len(sequence) > 300 or
                    not isinstance(title, str) or not title.strip() or len(title) > 1000):
                raise ValueError(label + ' job detail identity changed')
            expected_url = feed.origin + prefix + '/job/' + sequence + '/' + quote(title.replace(' ', '-'), safe='-')
            if result['url'] != expected_url:
                raise ValueError(label + ' job detail URL changed')
            description = posting.get('description')
            location, employment = posting.get('cityStateCountry'), posting.get('type')
            if (location is not None and (not isinstance(location, str) or len(location) > 4000) or
                    employment is not None and (not isinstance(employment, str) or len(employment) > 200)):
                raise ValueError(label + ' job detail metadata is invalid')
        elif kind == 'workday':
            tenant, site = WORKDAY[key]
            path = urlsplit(result['url']).path
            prefix = f'/en-US/{site}'
            if not path.startswith(prefix + '/job/'):
                raise ValueError('Workday detail path is invalid')
            try:
                detail = feed.json(f'/wday/cxs/{tenant}/{site}' + path[len(prefix):])['jobPostingInfo']
            except requests.HTTPError as error:
                if error.response is None or error.response.status_code != 403:
                    raise
                if key == 'pwc':
                    reference = re.fullmatch(r'([0-9]+WD)(?:-[0-9]+)?', result['external_id'])
                    search_text = reference[1] if reference else None
                    unavailable_reason = 'pwc_detail_403_search_empty'
                else:
                    reference = re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,99}', result['external_id'])
                    search_text = result['external_id'] if reference else None
                    unavailable_reason = 'workday_detail_403_search_empty'
                if search_text is None:
                    raise
                # Workday may deny details for withdrawn roles. A denial alone
                # is insufficient: an exact official search must also be empty.
                search = feed.json(f'/wday/cxs/{tenant}/{site}/jobs', data=dict(
                    appliedFacets={}, limit=20, offset=0, searchText=search_text))
                if type(search.get('total')) is int and search['total'] == 0 and search.get('jobPostings') == []:
                    raise CareerJobUnavailable('Workday requisition is no longer published',
                                               reason=unavailable_reason) from error
                raise
            description = detail['jobDescription']
            if key == 'paradox' and (not isinstance(description, str) or
                                     not re.search(r'\bParadox\b', description, re.I)):
                raise ValueError('Workday posting is not a verified Paradox role')
            title, location = detail['title'], detail.get('location')
            additional = detail.get('additionalLocations') or []
            if not isinstance(additional, list) or any(not isinstance(value, str) for value in additional):
                raise ValueError('Workday additional locations are invalid')
            location = '; '.join(value for value in [location, *additional] if value) or None
            employment = detail.get('timeType')
        elif kind == 'jibe':
            identifier = result['external_id']
            if not isinstance(identifier, str) or not identifier.isascii() or not identifier.isdigit():
                raise ValueError('Career detail identifier is invalid')
            # Feed.json enforces the allowlisted host. Check the saved URL too
            # before trusting its identity for description updates.
            expected_url = feed.origin + '/jobs/' + identifier + '?lang=en-us'
            if result['url'] != expected_url:
                raise ValueError('Career detail URL is invalid')
            detail = feed.json('/api/jobs/' + identifier + '/en-us')
            if detail.get('slug') != identifier or detail.get('language') != 'en-us':
                raise ValueError('Career detail identity changed')
            description = detail['description']
            title, location = detail['title'], detail.get('full_location')
            employment = detail.get('employment_type')
        elif kind == 'oracle':
            payload = feed.json('/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails', params={
                'onlyData': 'true', 'finder': f'ById;Id={result["external_id"]},siteNumber={ORACLE[key]}'})
            details = payload['items']
            if len(details) != 1 or str(details[0]['Id']) != result['external_id']:
                raise ValueError('Oracle job detail identity changed')
            detail = details[0]
            if not detail.get('ExternalDescriptionStr'):
                raise ValueError('Oracle full description is unavailable')
            description = '\n'.join(detail.get(k) or '' for k in
                                    ('ExternalDescriptionStr', 'ExternalResponsibilitiesStr', 'ExternalQualificationsStr',
                                     'CorporateDescriptionStr', 'OrganizationDescriptionStr'))
            title, location = detail['Title'], detail.get('PrimaryLocation')
            employment = detail.get('JobSchedule')
        elif kind == 'bamboohr':
            identifier = result['external_id']
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9]{1,20}', identifier):
                raise ValueError('Invalid BambooHR posting identifier')
            detail = feed.json('/careers/' + identifier + '/detail')['result']['jobOpening']
            expected_url = feed.origin + '/careers/' + identifier
            if result['url'] != expected_url or detail['jobOpeningShareUrl'] != expected_url:
                raise ValueError('BambooHR posting identity changed')
            title, location = detail['jobOpeningName'], result.get('location')
            description, employment = detail['description'], detail.get('employmentStatusLabel')
        elif kind == 'trakstar':
            identifier = result['external_id']
            if not isinstance(identifier, str) or not re.fullmatch(r'fk[0-9a-z]{4,20}', identifier):
                raise ValueError('Invalid Trakstar posting identifier')
            text = feed.request('/jobs/' + identifier + '/')
            title_match = re.search(r'<div class="js-job-title[^"]*">([^<]+)</div>', text)
            if title_match is None:
                raise ValueError('Trakstar job title is missing')
            title = unescape(title_match[1]).strip()
            location = result.get('location')
            description = ''.join(Description(text, job_class='jobdesciption').parts)
            employment = raw.get('employmentType')
        elif kind == 'abnormal_careers':
            path = '/careers/jobs/' + result['external_id']
            if not re.fullmatch(r'/careers/jobs/[0-9a-f-]{36}', path) or result['url'] != feed.origin + path:
                raise ValueError('Invalid Abnormal AI posting identity')
            text = feed.request(path)
            canonical = [attrs.get('href') for attrs in Page(text).attributes if attrs.get('rel') == 'canonical']
            if canonical != [result['url']]:
                raise ValueError('Abnormal AI posting identity changed')
            description = ''.join(Description(text, job_class='leading-[1.8]').parts)
            title, location, employment = result['title'], result.get('location'), None
        elif kind in ('saphtml', 'sap'):
            description = ''.join(Description(feed.request(result['url'])).parts)
            title, location = result['title'], result.get('location')
            employment = raw.get('employmentType')
        else:
            detail = structured_job(feed.request(result['url']))
            if kind in ('yc', 'yc_company') and (not isinstance(detail.get('hiringOrganization'), dict) or
                               detail['hiringOrganization'].get('name') != raw.get('employer_name')):
                raise ValueError('YC job employer changed since fetching')
            description = detail['description']
            title = detail['title']
            employment = detail.get('employmentType')
            if isinstance(employment, list) and all(isinstance(value, str) for value in employment):
                employment = ', '.join(employment)
            places = detail.get('jobLocation') or []
            places = places if isinstance(places, list) else [places]
            location = '; '.join(', '.join(str(place['address'][k]) for k in
                                ('addressLocality', 'addressRegion', 'addressCountry') if place.get('address', {}).get(k))
                                for place in places) or None
        if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION:
            raise ValueError('Full career description is missing or exceeds its limit')
        if SOURCES[key][1] != 'sitemap' and title.strip() != result['title'].strip():
            raise ValueError('Career job title changed since fetching')
        raw['descriptionHtml'] = description
        raw['resolved_title'], raw['resolved_location'] = title, location or result.get('location')
        if employment:
            if not isinstance(employment, str) or len(employment) > 200:
                raise ValueError('Career employment type is invalid')
            raw['employmentType'] = employment
        result.update(raw_json=json.dumps(raw), title=title, location=location or result.get('location'))
        return result
    finally:
        feed.close()
