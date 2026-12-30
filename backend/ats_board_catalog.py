"""Validated CSV inventory; registration never activates an unverified feed."""

import csv
from datetime import datetime, timezone
import hashlib
from io import StringIO
from pathlib import Path
import re
from urllib.parse import urlsplit, urlunsplit

MAX_CSV_BYTES = 8 * 1024 * 1024
MAX_CSV_ROWS = 50000
ROSTER_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'refresh_roster.csv'


def refresh_roster():
    with ROSTER_PATH.open(encoding='utf-8', newline='') as stream:
        rows = list(csv.DictReader(stream,strict=True))
    roster = {row['source'].rstrip('/'): row['company'].strip() for row in rows}
    if len(rows)!=2000 or len(roster)!=2000 or '' in roster or not all(roster.values()):
        raise ValueError('Invalid refresh roster')
    return roster


REFRESH_ROSTER = refresh_roster()
ROSTER_SOURCES = frozenset(REFRESH_ROSTER)
FIELDS = {'platform', 'company', 'url', 'live', 'job_count'}
HOSTS = {'ashby': 'jobs.ashbyhq.com', 'greenhouse': 'boards.greenhouse.io',
         'lever': 'jobs.lever.co', 'smartrecruiters': 'jobs.smartrecruiters.com',
         'workable': 'apply.workable.com'}


def board_url(platform, value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4000 or any(ord(c) < 33 for c in value):
        raise ValueError('Invalid board URL text')
    parsed = urlsplit(value)
    host = parsed.hostname
    if (parsed.scheme != 'https' or not host or parsed.netloc.lower() != host or
            parsed.query or parsed.fragment or '\\' in parsed.path or
            any(part in ('.', '..') for part in parsed.path.split('/')) or
            re.search(r'%(?![0-9a-fA-F]{2})', parsed.path)):
        raise ValueError('Invalid board URL structure')
    if platform in HOSTS:
        allowed = (host == HOSTS[platform] or
                   platform == 'greenhouse' and host in ('job-boards.greenhouse.io', 'job-boards.eu.greenhouse.io') or
                   platform == 'lever' and host == 'jobs.eu.lever.co')
    elif platform in ('bamboohr', 'recruitee'):
        allowed = re.fullmatch(r'[a-z0-9][a-z0-9-]*\.' + platform + r'\.com', host) is not None
    elif platform == 'workday':
        allowed = re.fullmatch(r'[a-z0-9][a-z0-9-]*\.(?:impl-)?wd[0-9]+\.myworkdayjobs\.com', host) is not None
    else:
        allowed = False
    if not allowed:
        raise ValueError('Board URL does not belong to its ATS platform')
    return urlunsplit(('https', host, parsed.path.rstrip('/'), '', ''))


def read_csv(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_CSV_BYTES + 1)
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError('ATS CSV exceeds its size limit')
    reader = csv.DictReader(StringIO(raw.decode('utf-8-sig')), strict=True)
    if reader.fieldnames is None or len(reader.fieldnames) != len(FIELDS) or set(reader.fieldnames) != FIELDS:
        raise ValueError('ATS CSV requires platform, company, url, live and job_count columns')
    rows = []
    for line, row in enumerate(reader, 2):
        if len(rows) >= MAX_CSV_ROWS:
            raise ValueError('ATS CSV exceeds its row limit')
        if set(row) != FIELDS or any(not isinstance(value, str) for value in row.values()):
            raise ValueError('ATS CSV row has missing or extra fields at line ' + str(line))
        name = row['company'].strip()
        if not 1 <= len(name) <= 200 or any(ord(c) < 32 for c in name):
            raise ValueError('Invalid company name at line ' + str(line))
        if row['live'] not in ('True', 'False', ''):
            raise ValueError('Invalid reported live status at line ' + str(line))
        count = row['job_count']
        if count and (not re.fullmatch(r'[0-9]{1,7}', count) or int(count) > 1000000):
            raise ValueError('Invalid reported job count at line ' + str(line))
        rows.append(dict(platform=row['platform'], company_name=name, url=board_url(row['platform'], row['url']),
                         reported_live=None if row['live'] == '' else int(row['live'] == 'True'),
                         reported_job_count=int(count) if count else None))
    if not rows:
        raise ValueError('ATS CSV contains no boards')
    return rows, hashlib.sha256(raw).hexdigest()


def _company_keys(conn, rows=None):
    from backend.career_sources import BOARD_SLUGS, SOURCES, WORKABLE_ACCOUNTS, WORKDAY
    matches = {}
    if rows is None:
        rows = conn.execute('SELECT id,ats_type,board_slug,career_source FROM companies')
    for identity, ats, slug, source in rows:
        if source is None:
            key = (ats, slug)
        elif source in SOURCES:
            kind, origin = SOURCES[source][1:]
            if kind in ('ashby', 'greenhouse', 'lever', 'lever_paged'):
                key = ('lever' if kind == 'lever_paged' else kind, BOARD_SLUGS.get(source, source))
            elif kind == 'workday' and source in WORKDAY:
                key = ('workday', urlsplit(origin).hostname, WORKDAY[source][1])
            elif kind == 'bamboohr':
                key = ('bamboohr', urlsplit(origin).hostname)
            elif kind == 'workable':
                key = ('workable', WORKABLE_ACCOUNTS.get(source, source))
            else:
                continue
        else:
            continue
        matches.setdefault(key, set()).add(identity)
    return matches


def _existing_company(row, matches):
    parsed = urlsplit(row['url'])
    parts = [part for part in parsed.path.split('/') if part]
    platform = row['platform']
    if parsed.hostname in ('jobs.eu.lever.co', 'job-boards.eu.greenhouse.io'):
        return None  # Existing native adapters do not encode an EU region.
    if platform in ('ashby', 'greenhouse', 'lever', 'smartrecruiters', 'workable') and len(parts) == 1:
        key = (platform, parts[0])
    elif platform == 'bamboohr':
        key = (platform, parsed.hostname)
    elif platform == 'workday' and len(parts) == 1:
        key = (platform, parsed.hostname, parts[0])
    else:
        return None
    candidates = matches.get(key, ())
    return next(iter(candidates)) if len(candidates) == 1 else None


def import_csv(conn, path, now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Import timestamp must have a timezone')
    if conn.in_transaction:
        raise ValueError('Catalog import requires its own transaction')
    rows, digest = read_csv(path)
    expected = {(row['platform'], row['url']) for row in rows}
    matches = _company_keys(conn)
    before = conn.total_changes
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.executemany('''INSERT INTO ats_board_catalog
            (platform,company_name,url,reported_live,reported_job_count,company_id,source_sha256,imported_at)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(platform,url) DO NOTHING''',
            ((row['platform'], row['company_name'], row['url'], row['reported_live'], row['reported_job_count'],
              _existing_company(row, matches), digest, now.astimezone(timezone.utc).isoformat()) for row in rows))
        present = {tuple(key) for key in conn.execute('SELECT platform,url FROM ats_board_catalog')
                   if tuple(key) in expected}
        if len(present) != len(expected):
            raise ValueError('ATS CSV import coverage is incomplete; transaction rolled back')
    return dict(rows=len(rows), unique_boards=len(expected), inserted=conn.total_changes - before,
                accounted_for=len(present), missing=0, source_sha256=digest)
