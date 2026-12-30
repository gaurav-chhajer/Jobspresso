"""Bounded public listing adapters for the imported, board-owned ATS catalog."""

import hashlib
import json
import math
import re
import time
from threading import Event
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

import requests

from backend import ats_board_catalog, career_sources

MAX_BOARD_JOBS = 50000
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
PLATFORMS = frozenset(('ashby','greenhouse','lever','bamboohr','recruitee','smartrecruiters','workable','workday'))


class BoardConfigurationRequired(ValueError):
    """A tenant root does not identify a public Workday career site."""


class CatalogFeed(career_sources.Feed):
    """Reuse established read recovery, cancellation and explicit session ownership."""

    def __init__(self, board, deadline, stop=None):
        if not isinstance(board, dict) or board.get('platform') not in PLATFORMS:
            raise ValueError('Invalid catalog board')
        canonical = ats_board_catalog.board_url(board['platform'], board.get('url'))
        if type(deadline) not in (int,float) or not math.isfinite(deadline) or deadline <= time.monotonic():
            raise ValueError('Catalog deadline expired')
        if stop is not None and not isinstance(stop, Event):
            raise ValueError('Invalid catalog cancellation')
        parsed = urlsplit(canonical)
        self.platform = board['platform']
        self.slug = unquote(parsed.path.strip('/'),errors='strict')
        if '\\' in self.slug or any(part in ('.','..') for part in self.slug.split('/')):
            raise ValueError('Invalid decoded catalog board path')
        self.board_origin = 'https://' + parsed.hostname
        origins = {'ashby':'https://api.ashbyhq.com', 'greenhouse':'https://boards-api.greenhouse.io',
                   'lever':'https://api.eu.lever.co' if parsed.hostname == 'jobs.eu.lever.co' else 'https://api.lever.co',
                   'smartrecruiters':'https://api.smartrecruiters.com', 'workable':'https://apply.workable.com'}
        self.origin = origins.get(self.platform, self.board_origin)
        self.key = 'catalog_' + self.platform
        self.deadline, self.stop = deadline, stop
        self.session = requests.Session()

    def _request_once(self, url, data, params, remaining):
        with self.session.request('POST' if data is not None else 'GET', url, json=data, params=params,
                                  timeout=(min(10,remaining),min(60,remaining)),
                                  allow_redirects=False, stream=True) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError('Catalog feed redirected or returned an unexpected status')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                self.check_stopped()
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES or time.monotonic() >= self.deadline:
                    raise ValueError('Catalog response exceeds its size or time budget')
                chunks.append(chunk)
            return b''.join(chunks).decode('utf-8')


def _text(value, label, maximum, optional=False):
    if optional and value in (None,''):
        return None
    if not isinstance(value,str) or not value.strip() or len(value)>maximum:
        raise ValueError('Invalid catalog ' + label)
    return value


def _job(identity, title, location, url, description=None, employment=None, department=None):
    if type(identity) not in (str,int) or type(identity) is bool:
        raise ValueError('Invalid catalog job identity')
    identity = _text(str(identity),'identity',300)
    parsed = urlsplit(_text(url,'application URL',4000))
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.port
            or any(ord(char)<33 for char in url)):
        raise ValueError('Invalid catalog application URL')
    raw = {}
    if description is not None:
        raw['descriptionHtml'] = _text(description,'description',career_sources.MAX_DESCRIPTION)
    if employment not in (None,''):
        raw['employmentType'] = _text(employment,'employment type',200)
    return dict(external_id=identity,title=_text(title,'title',1000),
                location=_text(location,'location',4000,True),url=url,
                department=_text(department,'department',4000,True),raw_json=raw)


def _items(value):
    if not isinstance(value,list) or len(value)>MAX_BOARD_JOBS or any(not isinstance(item,dict) for item in value):
        raise ValueError('Invalid or oversized catalog listing')
    return value


def _count(value):
    if type(value) is not int or not 0<=value<=MAX_BOARD_JOBS:
        raise ValueError('Invalid catalog advertised count')
    return value


def _simple(feed):
    platform, slug = feed.platform, quote(feed.slug,safe='')
    if platform in ('greenhouse','ashby'):
        path = '/v1/boards/'+slug+'/jobs?content=true' if platform=='greenhouse' else '/posting-api/job-board/'+slug
        value = feed.json(path)
        items = _items(value['jobs'])
        if platform=='greenhouse' and _count(value['meta']['total'])!=len(items):
            raise ValueError('Greenhouse catalog coverage incomplete')
        rows = []
        for item in items:
            if platform=='greenhouse':
                location = item.get('location') or {}
                if not isinstance(location,dict):
                    raise ValueError('Invalid catalog location')
                rows.append(_job(item['id'],item['title'],location.get('name'),item['absolute_url'],item['content']))
            else:
                if item.get('isListed') is False:
                    continue
                rows.append(_job(item['id'],item['title'],item.get('location'),item['jobUrl'],
                                 item['descriptionHtml'],item.get('employmentType'),item.get('department')))
        return rows
    if platform=='lever':
        items = _items(json.loads(feed.request('/v0/postings/'+slug,params={'mode':'json'})))
        rows = []
        for item in items:
            sections = _items(item.get('lists',[]))
            parts = [item.get('description') or '',*[section.get('content') or '' for section in sections],item.get('additional') or '']
            if any(not isinstance(part,str) for part in parts):
                raise ValueError('Invalid Lever description sections')
            category = item.get('categories') or {}
            if not isinstance(category,dict):
                raise ValueError('Invalid Lever categories')
            description = '\n'.join(parts)
            rows.append(_job(item['id'],item['text'],category.get('location'),item['hostedUrl'],
                             description if description.strip() else None,
                             category.get('commitment'),category.get('team')))
        return rows
    if platform=='bamboohr':
        items = _items(feed.json('/careers/list')['result'])
        rows = []
        for item in items:
            identity = str(item['id'])
            if not re.fullmatch(r'[0-9]{1,20}',identity):
                raise ValueError('Invalid BambooHR catalog identity')
            location = item.get('atsLocation') or {}
            if not isinstance(location,dict):
                raise ValueError('Invalid BambooHR catalog location')
            parts = [location[field] for field in ('city','state','country') if location.get(field)]
            if any(not isinstance(part,str) for part in parts):
                raise ValueError('Invalid BambooHR catalog location')
            rows.append(_job(identity,item['jobOpeningName'],', '.join(parts) or None,
                             feed.board_origin+'/careers/'+identity,employment=item.get('employmentStatusLabel'),
                             department=item.get('departmentLabel')))
        return rows
    if platform=='recruitee':
        text = feed.request('/api/feeds/offers.xml')
        if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',text,re.I):
            raise ValueError('Unsafe catalog XML declaration')
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as error:
            raise ValueError('Invalid Recruitee XML feed') from error
        if root.tag!='offers' or any(node.tag!='offer' for node in root) or len(root)>MAX_BOARD_JOBS:
            raise ValueError('Invalid Recruitee public XML feed')
        rows = []
        for item in root:
            description = '\n'.join(item.findtext(field) or '' for field in ('description','requirements'))
            rows.append(_job(item.findtext('id'),item.findtext('title'),item.findtext('location') or item.findtext('city'),
                             item.findtext('careers_url'),description,department=item.findtext('department') or None))
        return rows
    if platform=='workable':
        items = _items(feed.json('/api/v1/widget/accounts/'+slug,params={'details':'true'})['jobs'])
        merged = {}
        for item in items:
            places = _items(item.get('locations') or [])
            location = '; '.join(', '.join(str(place[key]) for key in ('city','country') if place.get(key)) for place in places) or None
            row = _job(item['shortcode'],item['title'],location,item['application_url'],item['description'],
                       item.get('employment_type'),item.get('department') or None)
            previous = merged.get(row['external_id'])
            if previous:
                if any(previous[field]!=row[field] for field in ('title','url','department','raw_json')):
                    raise ValueError('Conflicting Workable catalog identity')
                previous['location'] = '; '.join(dict.fromkeys(filter(None,[previous['location'],location]))) or None
            else:
                merged[row['external_id']] = row
        return list(merged.values())
    raise ValueError('Catalog platform needs a paginated adapter')


def _workday_placeholder(item):
    fields=item.get('bulletFields')
    path=item.get('externalPath')
    if (isinstance(path,str) and path.startswith('/job/') and '_' in path
            and not item.get('title') and len(path)<=4000):
        return path.rsplit('_',1)[-1]
    return (set(item)=={'bulletFields'} and isinstance(fields,list) and len(fields)==1
            and isinstance(fields[0],str) and re.fullmatch(r'[A-Za-z0-9.-]{1,100}',fields[0]) and fields[0])


def _paginated(feed,coverage=None):
    platform = feed.platform
    if platform=='workday':
        if not feed.slug or '/' in feed.slug:
            raise BoardConfigurationRequired('Workday catalog entry needs one confirmed site path')
        tenant = urlsplit(feed.board_origin).hostname.split('.')[0]
        path = '/wday/cxs/'+quote(tenant,safe='')+'/'+quote(feed.slug,safe='')+'/jobs'
        def page(offset):
            value = feed.json(path,data=dict(appliedFacets={},limit=20,offset=offset,searchText=''))
            return _count(value['total']),_items(value['jobPostings'])
    else:
        path = '/v1/companies/'+quote(feed.slug,safe='')+'/postings'
        def page(offset):
            value = feed.json(path,params={'limit':100,'offset':offset})
            return _count(value['totalFound']),_items(value['content'])
    expected, items = page(0)
    rows, seen = [],set()
    placeholders=set()
    paths={}
    repeated=0
    while True:
        feed.check_stopped()
        if not items and len(rows)!=expected:
            raise ValueError('Catalog pagination ended before advertised count')
        for item in items:
            if platform=='workday':
                identifier=_workday_placeholder(item) if coverage is not None else None
                if identifier:
                    if identifier in placeholders:
                        raise ValueError('Repeated Workday placeholder')
                    placeholders.add(identifier)
                    continue
                external = item['externalPath']
                if not isinstance(external,str) or not external.startswith('/job/') or '_' not in external:
                    raise ValueError('Invalid catalog Workday path')
                identity = external.rsplit('_',1)[1]
                if coverage is not None and identity in paths and paths[identity]==external:
                    repeated+=1
                    continue
                paths[identity]=external
                location = item.get('locationsText')
                if isinstance(location,str) and re.fullmatch(r'[0-9]+ Locations',location,re.I):
                    location = None  # A count is not geographic evidence; detail supplies locations.
                row = _job(identity,item['title'],location,feed.board_origin+'/en-US/'+quote(feed.slug,safe='')+external)
                row['raw_json']['catalog_detail_path'] = '/wday/cxs/'+tenant+'/'+quote(feed.slug,safe='')+external
            else:
                if str(item['company']['identifier']).casefold()!=feed.slug.casefold():
                    raise ValueError('Catalog posting employer changed')
                identity = str(item['id'])
                if not re.fullmatch(r'[A-Za-z0-9-]{1,100}',identity):
                    raise ValueError('Invalid catalog SmartRecruiters identity')
                place = item.get('location') or {}
                if not isinstance(place,dict):
                    raise ValueError('Invalid catalog posting location')
                row = _job(identity,item['name'],place.get('fullLocation'),
                           'https://jobs.smartrecruiters.com/'+feed.slug+'/'+identity)
                row['raw_json']['catalog_detail_path'] = path+'/'+identity
            if row['external_id'] in seen:
                raise ValueError('Repeated catalog page cannot establish complete coverage')
            seen.add(row['external_id'])
            rows.append(row)
        received=len(rows)+len(placeholders)+repeated
        if received>expected:
            raise ValueError('Catalog pagination exceeded advertised count')
        if received==expected:
            break
        count,items = page(received)
        if count!=expected and not (platform=='workday' and count==0):
            raise ValueError('Catalog advertised count changed during pagination')
    final_count, first = page(0)
    if placeholders:
        if not rows or placeholders.intersection(seen):
            raise ValueError('Ambiguous Workday inventory')
        coverage['unpublished']=len(placeholders)
        first=[item for item in first if _workday_placeholder(item) not in placeholders]
    if repeated:
        coverage['repeated']=repeated
        first=list({item['externalPath']:item for item in first}.values())
    first_ids = {str(item['externalPath']).rsplit('_',1)[-1] if platform=='workday' else str(item['id']) for item in first}
    if final_count!=expected or len(first)>len(rows) or not first_ids.issubset(seen):
        raise ValueError('Catalog inventory changed during final reconciliation')
    return rows


def fetch(board, deadline, stop=None, *, coverage=None):
    feed = CatalogFeed(board,deadline,stop)
    try:
        feed.check_stopped()
        rows = _paginated(feed,coverage) if feed.platform in ('workday','smartrecruiters') else _simple(feed)
        if time.monotonic() >= deadline:
            raise ValueError('Catalog fetch exceeded its time budget')
        if len(rows)>MAX_BOARD_JOBS or len({row['external_id'] for row in rows})!=len(rows):
            raise ValueError('Catalog inventory has duplicate or excessive jobs')
        for row in rows:
            row['raw_json']['catalog_platform'] = feed.platform
            row['raw_json']['catalog_board_url'] = ats_board_catalog.board_url(board['platform'],board['url'])
            row['raw_json']['listing_version'] = hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest()
        return rows
    finally:
        feed.close()


def prepare_job(board, row, deadline, stop=None):
    """Retrieve full text only after title/location eligibility shortlisted a posting."""
    if not isinstance(row,dict) or not isinstance(row.get('raw_json'),dict):
        raise ValueError('Invalid catalog candidate')
    result = dict(row,raw_json=dict(row['raw_json']))
    canonical = ats_board_catalog.board_url(board['platform'],board['url'])
    raw = result['raw_json']
    if raw.get('catalog_board_url')!=canonical or raw.get('catalog_platform')!=board['platform']:
        raise ValueError('Catalog candidate belongs to another board')
    if raw.get('descriptionHtml'):
        _text(raw['descriptionHtml'],'description',career_sources.MAX_DESCRIPTION)
        return result
    feed = CatalogFeed(board,deadline,stop)
    try:
        identity = result['external_id']
        if feed.platform=='bamboohr':
            if not isinstance(identity,str) or not re.fullmatch(r'[0-9]{1,20}',identity):
                raise ValueError('Invalid BambooHR candidate')
            value = feed.json('/careers/'+identity+'/detail')['result']['jobOpening']
            if value['jobOpeningShareUrl']!=result['url']:
                raise ValueError('BambooHR candidate identity changed')
            description = value['description']
            result['title'] = _text(value['jobOpeningName'],'title',1000)
        elif feed.platform=='smartrecruiters':
            if not isinstance(identity,str) or not re.fullmatch(r'[A-Za-z0-9-]{1,100}',identity):
                raise ValueError('Invalid SmartRecruiters candidate')
            value = feed.json('/v1/companies/'+quote(feed.slug,safe='')+'/postings/'+identity)
            if str(value['id'])!=identity or str(value['company']['identifier']).casefold()!=feed.slug.casefold():
                raise ValueError('SmartRecruiters candidate identity changed')
            sections = value['jobAd']['sections']
            parts = [sections['jobDescription']['text']]
            parts.extend(sections[name]['text'] for name in ('qualifications','additionalInformation') if name in sections)
            if any(not isinstance(part,str) for part in parts):
                raise ValueError('Invalid catalog description sections')
            description = '\n'.join(parts)
            result['title'] = _text(value['name'],'title',1000)
        elif feed.platform=='workday':
            tenant = urlsplit(feed.board_origin).hostname.split('.')[0]
            prefix = '/wday/cxs/'+tenant+'/'+quote(feed.slug,safe='')+'/job/'
            path = raw.get('catalog_detail_path')
            if (not isinstance(path,str) or not path.startswith(prefix) or
                    any(part in ('.','..') for part in urlsplit(path).path.split('/')) or
                    urlsplit(path).query or urlsplit(path).fragment):
                raise ValueError('Invalid Workday candidate detail path')
            value = feed.json(path)['jobPostingInfo']
            requisition = value.get('jobReqId')
            if requisition != identity:
                # Wells Fargo can publish a numbered posting under the base requisition.
                # Require the exact official posting URL and title before accepting the detail.
                public_url = 'https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs/job/' + path[len(prefix):]
                if not (canonical == 'https://wf.wd1.myworkdayjobs.com/wellsfargojobs'
                        and isinstance(requisition, str) and re.fullmatch(r'R-[0-9]+', requisition)
                        and isinstance(identity, str) and re.fullmatch(re.escape(requisition) + r'-[1-9][0-9]*', identity)
                        and value.get('externalUrl') == public_url and value.get('title') == result['title']):
                    raise ValueError('Workday candidate identity changed')
            description = value['jobDescription']
            result['title'] = _text(value['title'],'title',1000)
            places = value.get('additionalLocations') or []
            if not isinstance(places,list) or any(not isinstance(place,str) for place in places):
                raise ValueError('Invalid Workday additional locations')
            location = value.get('location')
            _text(location,'location',4000,True)
            result['location'] = _text('; '.join(filter(None,[location,*places])) or None,'location',4000,True)
            if value.get('timeType') not in (None,''):
                raw['employmentType'] = _text(value['timeType'],'employment type',200)
        else:
            raise ValueError('Full catalog description missing from listing')
        raw['descriptionHtml'] = _text(description,'description',career_sources.MAX_DESCRIPTION)
        raw['listing_version'] = hashlib.sha256(json.dumps(result,sort_keys=True).encode()).hexdigest()
        return result
    finally:
        feed.close()
