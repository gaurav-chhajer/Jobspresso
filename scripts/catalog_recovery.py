"""Durable catalog scheduling; source downloads never share SQLite or HTTP sessions."""
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing
from datetime import datetime, timedelta, timezone
import threading
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
import zlib

import requests

from backend import ats_board_catalog, catalog_sources, pipeline_skeleton as pipeline, role_titles
from backend.catalog_ingestion import BOARD_BATCH_SIZE, MAX_PROFILES
from backend.job_ingestion import observation_batches
from scripts import fetch_recovery, job_text_cache, run_cloud_worker as worker

logger=logging.getLogger(__name__)
STATE_PATH=Path(__file__).resolve().parents[1]/'data/catalog_recovery.db'
REFRESH_SECONDS=24*60*60
ROSTER_REFRESH_SECONDS=30*60
CATALOG_WORKERS=16
BATCH_WAIT_SECONDS=5
PROVIDER_LIMITS={platform: threading.BoundedSemaphore(12 if platform=='workday' else 4)
                 for platform in catalog_sources.PLATFORMS}
SYNC_SECONDS=60*60
BOARD_SECONDS=300
LARGE_BOARD_SECONDS=3600
MAX_INVENTORY_BYTES=8*1024*1024
MAX_TOTAL_INVENTORY_BYTES=128*1024*1024
MAX_UNPACKED_INVENTORY_BYTES=16*1024*1024


def roster_due_boards(conn, now, *, roster_only=False):
    # Recover pending writes first. Old daily deadlines are shortened only for
    # successful roster reads, preserving failure backoff and disabled boards.
    with conn:
        conn.execute('CREATE TEMP TABLE IF NOT EXISTS refresh_sources(url TEXT PRIMARY KEY)')
        conn.executemany('INSERT OR IGNORE INTO refresh_sources VALUES(?)',
                         ((url,) for url in ats_board_catalog.ROSTER_SOURCES))
    return conn.execute("""
        SELECT b.board_id FROM boards b
        LEFT JOIN refresh_sources r ON r.url=rtrim(json_extract(b.configuration,'$.url'),'/')
        WHERE (?=0 OR r.url IS NOT NULL OR b.report IS NOT NULL)
          AND (b.due<=? OR (r.url IS NOT NULL AND b.state='saved'
              AND unixepoch(b.last_success)<=?))
        ORDER BY b.report IS NULL, r.url IS NULL,
                 CASE WHEN b.state='saved' THEN unixepoch(b.last_success) ELSE b.due END,
                 b.board_id
    """, (roster_only, now, now-ROSTER_REFRESH_SECONDS)).fetchall()


def connect(path):
    conn=fetch_recovery.connect(path)
    with conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS boards (
            board_id INTEGER PRIMARY KEY, configuration TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', due REAL NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, company_id INTEGER,
            listing_count INTEGER NOT NULL DEFAULT 0, eligible_count INTEGER NOT NULL DEFAULT 0,
            fetched_at TEXT, last_success TEXT, error TEXT NOT NULL DEFAULT '',
            inventory BLOB, report TEXT)''')
        conn.execute('CREATE TABLE IF NOT EXISTS metadata(name TEXT PRIMARY KEY,value TEXT NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS boards_due ON boards(due,board_id)')
    return conn


def _identifier(value):
    return type(value) is int and 1<=value<=2147483647


def _fingerprint(value):
    return isinstance(value,str) and re.fullmatch(r'[0-9a-f]{64}',value) is not None


def validate_board(value):
    if (not isinstance(value,dict) or not _identifier(value.get('id')) or
            not _fingerprint(value.get('fingerprint')) or
            not isinstance(value.get('company_name'),str) or not 1<=len(value['company_name'])<=200 or
            value.get('company_id') is not None and not _identifier(value['company_id']) or
            type(value.get('managed_by_legacy')) is not bool or
            type(value.get('disabled',False)) is not bool):
        raise ValueError('Invalid catalog board configuration')
    ats_board_catalog.board_url(value.get('platform'),value.get('url'))
    count=value.get('reported_job_count')
    if count is not None and (type(count) is not int or not 0<=count<=1000000):
        raise ValueError('Invalid catalog reported count')
    return value


def synchronize(conn,client,now,stop,deadline,*,roster_only=False):
    scope=hashlib.sha256(fetch_recovery.encode(sorted(ats_board_catalog.ROSTER_SOURCES)).encode()).hexdigest() if roster_only else 'all'
    previous_scope=conn.execute("SELECT value FROM metadata WHERE name='sync_scope'").fetchone()
    if (previous_scope[0] if previous_scope else 'all')!=scope:
        with conn:
            conn.execute("UPDATE metadata SET value='0' WHERE name IN ('sync_cursor','sync_seen','sync_total','synchronized_at')")
            conn.execute("INSERT INTO metadata VALUES('sync_scope',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",(scope,))
    saved=conn.execute("SELECT value FROM metadata WHERE name='synchronized_at'").fetchone()
    if saved and now-float(saved[0])<SYNC_SECONDS:
        return
    metadata=dict(conn.execute("SELECT name,value FROM metadata WHERE name IN ('sync_cursor','sync_seen','sync_total')"))
    after=int(metadata.get('sync_cursor','0'))
    seen_count=int(metadata.get('sync_seen','0'))
    total=int(metadata['sync_total']) if 'sync_total' in metadata else None
    if not 0<=after<=2147483647 or not 0<=seen_count<=ats_board_catalog.MAX_CSV_ROWS:
        raise ValueError('Invalid saved catalog synchronization cursor')
    next_pulse=time.monotonic()+60
    for page_number in range(ats_board_catalog.MAX_CSV_ROWS//100+1):
        if stop.is_set():
            return
        if time.monotonic()>=deadline-120:
            raise RuntimeError('Catalog metadata synchronization budget expired; cursor retained')
        value=client.call('catalog-boards?after='+str(after)+('&roster=1' if roster_only else ''))
        rows=value.get('boards')
        if after==0:
            total=value.get('total')
            if type(total) is not int or not 0<=total<=ats_board_catalog.MAX_CSV_ROWS:
                raise ValueError('Invalid catalog total')
        if not isinstance(rows,list) or len(rows)>100:
            raise ValueError('Invalid catalog page')
        following=value.get('next')
        if following is not None and (not _identifier(following) or not rows or
                not isinstance(rows[-1],dict) or following!=rows[-1].get('id') or following<=after):
            raise ValueError('Invalid catalog continuation')
        previous_id=after
        with conn:
            for board in rows:
                validate_board(board)
                if board['id']<=previous_id:
                    raise ValueError('Catalog cursor repeated an identity')
                previous_id=board['id']
                previous=conn.execute('SELECT configuration FROM boards WHERE board_id=?',(board['id'],)).fetchone()
                changed=previous and json.loads(previous[0])['fingerprint']!=board['fingerprint']
                if changed:
                    conn.execute("UPDATE boards SET state='pending',due=0,attempts=0,inventory=NULL,report=NULL WHERE board_id=?",(board['id'],))
                conn.execute('''INSERT INTO boards(board_id,configuration,company_id) VALUES(?,?,?)
                    ON CONFLICT(board_id) DO UPDATE SET configuration=excluded.configuration,
                    company_id=coalesce(excluded.company_id,boards.company_id)''',
                    (board['id'],fetch_recovery.encode(board),board.get('company_id')))
            seen_count+=len(rows)
            if total is None or seen_count>ats_board_catalog.MAX_CSV_ROWS:
                raise ValueError('Catalog synchronization exceeds its bound')
            for name,saved_value in (('sync_cursor',previous_id),('sync_seen',seen_count),('sync_total',total)):
                conn.execute('INSERT INTO metadata VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',(name,str(saved_value)))
        if following is None:
            if seen_count!=total:
                with conn:
                    conn.execute("UPDATE metadata SET value='0' WHERE name IN ('sync_cursor','sync_seen','sync_total')")
                raise ValueError('Catalog pagination coverage is incomplete')
            with conn:
                conn.execute("INSERT INTO metadata VALUES('synchronized_at',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",(str(now),))
                conn.execute("UPDATE metadata SET value='0' WHERE name IN ('sync_cursor','sync_seen','sync_total')")
            return
        after=following
        if time.monotonic()>=next_pulse:
            worker.report_health(client,'catalog','running')
            next_pulse=time.monotonic()+60
    raise ValueError('Catalog page limit reached')


def profiles(client,stop,deadline):
    result=[];after=0;seen=set()
    for _ in range(MAX_PROFILES//10+1):
        if stop.is_set():
            return []
        if time.monotonic()>=deadline-120:
            raise RuntimeError('Catalog profile read exceeded its round budget')
        payload=client.call('catalog-profiles?after='+str(after))
        rows=payload.get('profiles')
        if not isinstance(rows,list) or len(rows)>10:
            raise ValueError('Invalid catalog profile page')
        for profile in rows:
            user=profile.get('user') if isinstance(profile,dict) else None
            value=profile.get('profile') if isinstance(profile,dict) else None
            if (not isinstance(user,dict) or not _identifier(user.get('id')) or user['id'] in seen or
                    not isinstance(user.get('preferences_json'),str) or len(user['preferences_json'])>65536 or
                    type(user.get('_admin_india_only')) is not bool or not isinstance(value,dict) or value.get('status')!='ready' or
                    not isinstance(value.get('families'),list) or not 1<=len(value['families'])<=role_titles.MAX_FAMILIES or
                    not _fingerprint(profile.get('fingerprint')) or type(profile.get('selected')) is not bool or
                    not isinstance(profile.get('company_ids'),list) or len(profile['company_ids'])>1000 or
                    any(not _identifier(identity) for identity in profile['company_ids'])):
                raise ValueError('Invalid catalog matching profile')
            preferences=json.loads(user['preferences_json'])
            if not isinstance(preferences,dict):
                raise ValueError('Invalid catalog preferences')
            for family in value['families']:
                if (not isinstance(family,dict) or not isinstance(family.get('family'),str) or
                        not isinstance(family.get('aliases'),list) or not 1<=len(family['aliases'])<=role_titles.MAX_ALIASES or
                        any(not isinstance(alias,str) or not alias.strip() or len(alias)>role_titles.MAX_TITLE_LENGTH for alias in family['aliases'])):
                    raise ValueError('Invalid catalog role family')
            seen.add(user['id']);result.append(profile)
        if len(result)>MAX_PROFILES:
            raise ValueError('Too many catalog matching profiles')
        following=payload.get('next')
        if following is None:
            return result
        if not _identifier(following) or following<=after:
            raise ValueError('Invalid profile continuation')
        after=following
    raise ValueError('Catalog profile page limit reached')


def _matches(job,profile,company_id):
    if profile['selected'] and company_id not in profile.get('_company_ids',profile['company_ids']):
        return False
    if role_titles.match_index(job['title'],profile['profile']) is None:
        return False
    user=dict(profile['user'])
    raw=job['raw_json']
    candidate=dict(job,raw_json=json.dumps(raw))
    return bool(pipeline.filter_jobs_for_user([candidate],user))


def _bounded_stage(board, deadline, stop, slots, operation, *args):
    limit = PROVIDER_LIMITS[board['platform']]
    while not stop.is_set() and time.monotonic() < deadline-120:
        if not limit.acquire(timeout=1):
            continue
        try:
            if slots is not None and not slots.acquire(timeout=1):
                continue
            try:
                return operation(board, deadline, stop, *args)
            finally:
                if slots is not None:
                    slots.release()
        finally:
            limit.release()
    raise RuntimeError('Catalog download cancelled before provider admission')


def _listing_stage(board, deadline, stop):
    budget = LARGE_BOARD_SECONDS if (board.get('reported_job_count') or 0)>=10000 else BOARD_SECONDS
    started = time.monotonic()
    coverage={}
    options={'coverage':coverage} if board['platform']=='workday' else {}
    jobs = catalog_sources.fetch(board, min(deadline-120, started+budget), stop,**options)
    return jobs, started, time.monotonic(), datetime.now(timezone.utc).isoformat(),coverage


def _description_stage(board, deadline, stop, matching, listing, cache=None):
    jobs, started, listed, fetched_at, coverage = listing
    source_deadline = min(deadline-120, time.monotonic()+BOARD_SECONDS)
    identities=sorted(job['external_id'] for job in jobs)
    inventory=zlib.compress(fetch_recovery.encode(identities).encode())
    if len(inventory)>MAX_INVENTORY_BYTES:
        raise ValueError('Catalog inventory spool exceeds its bound')
    shortlisted=set()
    for profile in matching:
        if profile['selected'] and board.get('company_id') not in profile.get('_company_ids',profile['company_ids']):
            continue
        # The shared title selector orders database rows by id. These keys
        # exist only for this local ordering and are never uploaded as job IDs.
        candidates=role_titles.select([dict(job,id=index) for index,job in enumerate(jobs)],profile['profile'])
        user=dict(profile['user'])
        preferences=json.loads(user['preferences_json'])
        preferences.pop('employment_types',None)
        user['preferences_json']=json.dumps(preferences)
        user['_admin_india_only']=False
        # Missing listing-only fields cannot veto a full-detail check.
        coarse=[dict(job,raw_json=json.dumps({key:job['raw_json'][key] for key in ('employmentType',) if key in job['raw_json']})) for job in candidates]
        shortlisted.update(job['external_id'] for job in pipeline.filter_jobs_for_user(coarse,user))
    eligible=[]
    reused={}
    versions={}
    missing=0
    for job in jobs:
        if stop.is_set() or time.monotonic()>=source_deadline:
            raise RuntimeError('Catalog candidate preparation cancelled or expired')
        if job['external_id'] not in shortlisted:
            continue
        identity=job['external_id']
        version=job['raw_json'].get('listing_version')
        prior=(cache or {}).get(identity)
        if (version and prior and prior['version']==version
                and time.time()-prior['checked']<REFRESH_SECONDS):
            versions[identity]=prior
            if prior['eligible']:
                reused[identity]=prior
            continue
        try:
            candidate=catalog_sources.prepare_job(board,job,source_deadline,stop)
        except (requests.RequestException,ValueError,KeyError,TypeError) as error:
            if stop.is_set() or time.monotonic()>=source_deadline:
                raise
            missing+=1
            logger.warning('Catalog detail deferred: board_id=%s error=%s',board['id'],type(error).__name__)
            continue
        matched=any(_matches(candidate,profile,board.get('company_id')) for profile in matching)
        if version and not job['raw_json'].get('descriptionHtml') and len(versions)<500:
            versions[identity]=dict(version=version,checked=time.time(),eligible=matched)
        if matched:
            eligible.append(candidate)
    logger.info('Catalog source timing: board_id=%s platform=%s listing_ms=%.0f preparation_ms=%.0f',
                board['id'],board['platform'],(listed-started)*1000,(time.monotonic()-listed)*1000)
    if coverage.get('unpublished'):
        logger.warning('Catalog retirement withheld: board_id=%s unpublished_rows=%d',
                       board['id'],coverage['unpublished'])
    if coverage.get('repeated'):
        logger.warning('Catalog pagination incomplete: board_id=%s repeated_rows=%d',
                       board['id'],coverage['repeated'])
    return dict(jobs=eligible,listing_count=len(jobs),inventory=inventory,unpublished=coverage.get('unpublished',0),
                fetched_at=fetched_at,versions=versions,reused=reused,missing=missing,
                repeated=coverage.get('repeated',0))



def download(board, matching, deadline, stop, slots=None):
    listing = _bounded_stage(board, deadline, stop, slots, _listing_stage)
    return _bounded_stage(board, deadline, stop, slots, _description_stage, matching, listing)


def _report(board,state,fetched,listing_count,eligible_count,profile_hash,error=''):
    return dict(board_id=board['id'],fingerprint=board['fingerprint'],state=state,fetched_at=fetched,
                listing_count=listing_count,eligible_count=eligible_count,
                saved_count=eligible_count if state=='verified' else 0,error_code=error,
                profile_fingerprint=profile_hash,inventory_digest='')


def inventory_ids(packed):
    if not isinstance(packed,bytes) or len(packed)>MAX_INVENTORY_BYTES:
        raise ValueError('Invalid local catalog inventory spool')
    try:
        decoder=zlib.decompressobj()
        raw=decoder.decompress(packed,MAX_UNPACKED_INVENTORY_BYTES+1)
    except zlib.error as error:
        raise ValueError('Invalid compressed catalog inventory') from error
    if len(raw)>MAX_UNPACKED_INVENTORY_BYTES or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ValueError('Catalog inventory expansion exceeds its bound')
    values=json.loads(raw)
    if (not isinstance(values,list) or len(values)>catalog_sources.MAX_BOARD_JOBS or
            any(not isinstance(value,str) or not value or len(value)>300 for value in values) or
            len(set(values))!=len(values)):
        raise ValueError('Invalid catalog source identity inventory')
    return set(values)


def reconcile(client,board,report,identifiers,stop,first_page=None):
    after=0
    for _ in range(2*catalog_sources.MAX_BOARD_JOBS//500+1):
        if stop.is_set():
            return False
        payload=(first_page if after==0 and first_page is not None else
                 client.call('catalog-open-jobs?board_id='+str(board['id'])+'&after='+str(after)))
        jobs=payload.get('jobs')
        if not isinstance(jobs,list) or len(jobs)>500:
            raise ValueError('Invalid hosted catalog identity page')
        missing=[]
        for job in jobs:
            if not isinstance(job,dict) or not _identifier(job.get('id')) or job['id']<=after or not isinstance(job.get('external_id'),str):
                raise ValueError('Invalid hosted catalog posting identity')
            if job['external_id'] not in identifiers:
                missing.append(job['external_id'])
        if missing:
            value=client.call('catalog-retire',dict(board_id=board['id'],fingerprint=board['fingerprint'],
                fetched_at=report['fetched_at'],inventory_digest=report['inventory_digest'],external_ids=missing))
            if type(value.get('retired')) is not int or not 0<=value['retired']<=len(missing):
                raise ValueError('Catalog retirement was not acknowledged')
        following=payload.get('next')
        if following is None:
            return True
        if not _identifier(following) or not jobs or following!=jobs[-1]['id'] or following<=after:
            raise ValueError('Invalid hosted catalog identity continuation')
        after=following
    raise ValueError('Hosted catalog identity page limit reached')


def finish(conn,client,row,deadline,stop,reports=None):
    board=json.loads(row['configuration'])
    started = time.monotonic()
    if row['state'] != 'reporting':
        feed=conn.execute('SELECT * FROM feeds WHERE company_id=?',(row['company_id'],)).fetchone()
        if feed is None:
            raise ValueError('Catalog durable transfer journal is missing')
        if feed['status']!='saved' or feed['payload']:
            fetch_recovery.attempt(conn,client,feed,deadline,stop)
            feed=conn.execute('SELECT * FROM feeds WHERE company_id=?',(row['company_id'],)).fetchone()
            if feed['status']!='saved' or feed['payload']:
                return
    transferred = time.monotonic()
    with conn:
        conn.execute("UPDATE boards SET state='reporting' WHERE board_id=?",(board['id'],))
    report=json.loads(row['report'])
    if reports is not None:
        reports.append((row,report))
        return
    reply=client.call('catalog-report',report)
    acknowledge(conn,client,row,report,reply,stop)
    logger.info('Catalog hosted timing: board_id=%s transfer_ms=%.0f report_and_reconcile_ms=%.0f',
                board['id'],(transferred-started)*1000,(time.monotonic()-transferred)*1000)


def acknowledge(conn,client,row,report,reply,stop):
    board=json.loads(row['configuration'])
    if reply.get('saved') is not True:
        raise ValueError('Catalog report was not acknowledged')
    if report['state']=='verified' and not report.get('unpublished') and not reconcile(client,board,report,inventory_ids(row['inventory']),stop,reply.get('page')):
        return
    with conn:
        conn.execute("UPDATE boards SET state='saved',due=?,attempts=0,last_success=?,error='',inventory=NULL,report=NULL WHERE board_id=?",
                     (time.time() + (ROSTER_REFRESH_SECONDS if board.get('url','').rstrip('/') in ats_board_catalog.ROSTER_SOURCES
                                     else REFRESH_SECONDS),row['fetched_at'],board['id']))
        pending_key = 'prepared:' + str(board['id'])
        saved_key = 'acknowledged:' + str(board['id'])
        conn.execute('DELETE FROM metadata WHERE name=?',(saved_key,))
        conn.execute('UPDATE metadata SET name=? WHERE name=?',(saved_key,pending_key))
        if report['state']!='verified':
            conn.execute("UPDATE boards SET state='failed',error=?,due=?,last_success=? WHERE board_id=?",
                         (report['error_code'],time.time()+ROSTER_REFRESH_SECONDS,row['last_success'],board['id']))
    logger.info('Catalog board acknowledged: board_id=%s source_jobs=%s eligible_jobs=%s',board['id'],row['listing_count'],row['eligible_count'])


def accept(conn,client,row,result,profile_hash,deadline,stop,activated=None,reports=None):
    board=json.loads(row['configuration'])
    used=conn.execute('SELECT coalesce(sum(length(inventory)),0) FROM boards').fetchone()[0]
    if used+len(result['inventory'])>MAX_TOTAL_INVENTORY_BYTES:
        raise ValueError('Catalog aggregate inventory spool exceeds its bound')
    started = time.monotonic()
    if activated is None:
        activated=client.call('catalog-activate',dict(board_id=board['id'],fingerprint=board['fingerprint'],listing_count=result['listing_count']))
    logger.info('Catalog activation timing: board_id=%s platform=%s activation_ms=%.0f',
                board['id'],board['platform'],(time.monotonic()-started)*1000)
    company=activated.get('company')
    if not isinstance(company,dict) or not _identifier(company.get('id')) or not _fingerprint(company.get('fingerprint')):
        raise ValueError('Invalid catalog activation response')
    if activated.get('disabled') is True or activated.get('managed_by_legacy') is True:
        board.update(company_id=company['id'],disabled=bool(activated.get('disabled')),managed_by_legacy=bool(activated.get('managed_by_legacy')))
        with conn:
            conn.execute("UPDATE boards SET state='delegated',company_id=?,configuration=?,due=? WHERE board_id=?",(company['id'],fetch_recovery.encode(board),time.time()+SYNC_SECONDS,board['id']))
        return
    # Never skip a write based on a local hash alone. The hosted board must
    # still own the active posting and its previous transfer must be acknowledged.
    key = str(board['id'])
    saved = conn.execute('SELECT value FROM metadata WHERE name=?',('acknowledged:'+key,)).fetchone()
    prior = json.loads(saved[0]) if saved else {}
    context = [company['fingerprint'],board['fingerprint'],profile_hash]
    previous_hashes = prior.get('hashes',{}) if prior.get('context') == context else {}
    active = activated.get('active_ids',[])
    if not isinstance(active,list) or len(active)>500 or not all(isinstance(x,str) for x in active):
        raise ValueError('Invalid catalog activation inventory')
    active = set(active)
    reused=result.get('reused',{})
    if not set(reused).issubset(active.intersection(previous_hashes)):
        with conn:
            conn.execute('DELETE FROM metadata WHERE name=?',('acknowledged:'+key,))
        raise ValueError('Cached posting no longer active, full detail refresh required')
    hashes = {identity:previous_hashes[identity] for identity in reused}
    changed = []
    # Unchanged postings are not uploaded again, but scoring still needs their text.
    for job,transfer in zip(result['jobs'],job_text_cache.store_and_slim(result['jobs'])):
        identity = job['external_id']
        digest = hashlib.sha256(fetch_recovery.encode(job).encode()).hexdigest()
        if identity not in active or previous_hashes.get(identity)!=digest:
            changed.append(transfer)
        if len(hashes)<500:
            hashes[identity]=digest
    serialized = None
    if changed:
        current=fetch_recovery.receipt(client,company['id'])
        previous=current['token'] if current else None
        envelope=dict(company_id=company['id'],fingerprint=company['fingerprint'],mode='observed')
        batches=list(observation_batches(envelope,changed,worker.MAX_JOBS,worker.MAX_BODY_BYTES-256))
        serialized=fetch_recovery.encode(dict(endpoint='observations',batches=batches,count=len(changed),complete=True))
        spool_used=conn.execute('SELECT coalesce(sum(length(cast(payload AS BLOB))),0) FROM feeds').fetchone()[0]
        if len(serialized.encode())>fetch_recovery.MAX_FEED_BYTES or spool_used+len(serialized.encode())>fetch_recovery.MAX_SPOOL_BYTES:
            raise ValueError('Catalog candidate spool exceeds its bound')
    eligible_count=len(result['jobs'])+len(reused)
    report=_report(board,'verified',result['fetched_at'],result['listing_count'],eligible_count,profile_hash)
    if result.get('missing') or result.get('repeated'):
        report.update(state='failed',error_code='source_invalid')
    if result.get('unpublished'):
        report['unpublished']=result['unpublished']
    report['inventory_digest']=hashlib.sha256(fetch_recovery.encode(sorted(inventory_ids(result['inventory']))).encode()).hexdigest()
    board['company_id']=company['id']
    with conn:
        conn.execute('INSERT INTO metadata VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value',
                     ('prepared:'+key,fetch_recovery.encode(dict(context=context,hashes=hashes,
                      versions={k:v for k,v in result.get('versions',{}).items()
                                if not v['eligible'] or k in hashes and k in active}))))
        if serialized is not None:
            conn.execute('''INSERT INTO feeds(company_id,company,status,payload,previous_token) VALUES(?,?,'transferring',?,?)
                ON CONFLICT(company_id) DO UPDATE SET company=excluded.company,status='transferring',payload=excluded.payload,
                previous_token=excluded.previous_token,batch_index=0,request=NULL,error='' ''',
                (company['id'],fetch_recovery.encode(company),serialized,previous))
        # Empty eligible sets still require a verified inventory and reconciliation.
        state = 'transferring' if serialized is not None else 'reporting'
        conn.execute("UPDATE boards SET state=?,company_id=?,configuration=?,inventory=?,fetched_at=?,listing_count=?,eligible_count=?,report=? WHERE board_id=?",
                     (state,company['id'],fetch_recovery.encode(board),result['inventory'],result['fetched_at'],result['listing_count'],eligible_count,fetch_recovery.encode(report),board['id']))
    finish(conn,client,conn.execute('SELECT * FROM boards WHERE board_id=?',(board['id'],)).fetchone(),deadline,stop,reports)


def flush_boards(conn,client,buffer,profile_hash,deadline,stop):
    reports = []
    def send(operation, entries, items):
        if not entries or stop.is_set():
            return
        try:
            response = client.call('catalog-batch',dict(operation=operation,items=items))
            results = response.get('results') if isinstance(response,dict) else None
            if not isinstance(results,list) or len(results)!=len(entries):
                raise ValueError('Incomplete catalog batch acknowledgement')
        except (requests.Timeout,requests.ConnectionError,ValueError) as error:
            if isinstance(error,requests.exceptions.SSLError):
                raise
            # An unknown outcome must not replace a committed success with a
            # failure report. Retain the journal and replay after backoff.
            with conn:
                for row,_ in entries:
                    attempts=min(32,row['attempts']+1)
                    delay=min(ROSTER_REFRESH_SECONDS,60*2**min(attempts-1,6))
                    conn.execute("""UPDATE boards SET state=CASE WHEN report IS NULL THEN 'pending'
                                    ELSE state END, attempts=?,due=?,error='network_error' WHERE board_id=?""",
                                 (attempts,time.time()+delay,row['board_id']))
            logger.warning('Catalog batch unconfirmed: operation=%s count=%d error=%s',
                           operation,len(entries),type(error).__name__)
            return
        for (row,value),reply in zip(entries,results):
            if stop.is_set():
                return
            try:
                if not isinstance(reply,dict):
                    raise ValueError('Malformed catalog reply')
                if reply.get('status')==409:
                    raise worker.HostedInputsChanged('Catalog inputs changed')
                if (reply.get('status')!=200 or reply.get('board_id')!=row['board_id']
                        or not isinstance(reply.get('result'),dict)):
                    raise ValueError('Catalog batch item not acknowledged')
                if operation=='activate':
                    accept(conn,client,row,value,profile_hash,deadline,stop,reply['result'],reports)
                else:
                    acknowledge(conn,client,row,value,reply['result'],stop)
            except (requests.RequestException,ValueError,KeyError,TypeError,RuntimeError) as error:
                failed(conn,client,row,error,profile_hash)

    items=[dict(board_id=row['board_id'],fingerprint=json.loads(row['configuration'])['fingerprint'],
                listing_count=value['listing_count']) for row,value in buffer]
    send('activate',buffer,items)
    buffer.clear()
    send('report',reports,[report for _,report in reports])


def failed(conn,client,row,error,profile_hash,*,listing_failure=False):
    if isinstance(error,worker.HostedInputsChanged):
        # The server definitively fenced the current request before writing it.
        # Earlier acknowledged batches remain valid; refresh the latest inputs.
        with conn:
            current=conn.execute('SELECT company_id FROM boards WHERE board_id=?',(row['board_id'],)).fetchone()
            if current['company_id'] is not None:
                conn.execute("UPDATE feeds SET status='pending',payload=NULL,request=NULL,batch_index=0 WHERE company_id=?",(current['company_id'],))
            conn.execute("UPDATE boards SET state='pending',due=0,attempts=0,inventory=NULL,report=NULL,error='inputs_changed' WHERE board_id=?",(row['board_id'],))
            conn.execute("UPDATE metadata SET value='0' WHERE name='synchronized_at'")
        logger.info('Catalog inputs changed: board_id=%s; latest source configuration remains queued',row['board_id'])
        return
    response=error.response if isinstance(error,requests.RequestException) else None
    status=error.status if isinstance(error,worker.HostedOperationError) else response.status_code if response is not None else None
    missing_board = listing_failure and response is not None and status in (404,410)
    state='configuration_required' if isinstance(error,catalog_sources.BoardConfigurationRequired) else 'unavailable' if missing_board else 'failed'
    code=('configuration_required' if state=='configuration_required' else 'capacity_exceeded' if status==507 else
          'network_error' if isinstance(error,(requests.ConnectionError,requests.Timeout)) else
          'http_error' if status else 'source_invalid')
    attempts=min(row['attempts']+1,32)
    delay=REFRESH_SECONDS if state in ('configuration_required','unavailable') else min(3600,60*2**min(attempts-1,6))
    board=json.loads(row['configuration'])
    if board['url'].rstrip('/') in ats_board_catalog.ROSTER_SOURCES and state!='configuration_required':
        delay=min(delay,ROSTER_REFRESH_SECONDS)
    with conn:
        conn.execute('UPDATE boards SET state=CASE WHEN report IS NOT NULL THEN state ELSE ? END,due=?,attempts=?,error=? WHERE board_id=?',
                     (state,time.time()+delay,attempts,code,row['board_id']))
    # Advisory failures never claim an empty successful feed, or erase a prior success.
    current=conn.execute('SELECT fetched_at,report FROM boards WHERE board_id=?',(row['board_id'],)).fetchone()
    fetched=current['fetched_at'] if current['report'] else datetime.now(timezone.utc).isoformat()
    report=_report(board,state,fetched,0,0,profile_hash,code)
    try:
        reply=client.call('catalog-report',report)
        if reply.get('saved') is not True:
            raise ValueError('Catalog failure observation was not acknowledged')
    except (requests.RequestException,RuntimeError,ValueError) as report_error:
        report_status = report_error.status if isinstance(report_error,worker.HostedOperationError) else None
        logger.warning('Catalog failure report deferred: board_id=%s error=%s http_status=%s',
                       row['board_id'],type(report_error).__name__,report_status or 'unavailable')
    logger.warning('Catalog board pending: board_id=%s state=%s error=%s http_status=%s',row['board_id'],state,code,status or 'unavailable')


def due_boards(conn, now, *, retry_ids=None):
    """Give one due network retry a slot before the ordinary backlog."""
    if retry_ids is not None:
        if not 1 <= len(retry_ids) <= 10 or any(not _identifier(value) for value in retry_ids):
            raise ValueError('Select between one and ten valid catalog board IDs')
        placeholders = ','.join('?' for _ in retry_ids)
        return conn.execute(
            f"""SELECT board_id FROM boards WHERE due<=? AND state='failed'
                AND error='network_error' AND board_id IN ({placeholders}) ORDER BY due,board_id""",
            (now, *retry_ids)).fetchall()
    return conn.execute("""
        WITH oldest_retry AS (
            SELECT board_id FROM boards
            WHERE due<=? AND state='failed' AND error='network_error'
            ORDER BY due,board_id LIMIT 1
        )
        SELECT board_id FROM boards WHERE due<=?
        ORDER BY CASE WHEN board_id=(SELECT board_id FROM oldest_retry) THEN 0 ELSE 1 END,
                 due,board_id
    """, (now, now)).fetchall()


def run_round(client,deadline,stop,*,path=STATE_PATH,slots=None,retry_ids=None,roster_only=False):
    with closing(connect(path)) as conn:
        synchronize(conn,client,time.time(),stop,deadline,roster_only=roster_only)
        matching=profiles(client,stop,deadline)
        profile_hash=hashlib.sha256(fetch_recovery.encode(matching).encode()).hexdigest()
        matching=[dict(profile,_company_ids=frozenset(profile['company_ids'])) for profile in matching]
        old=conn.execute("SELECT value FROM metadata WHERE name='profile_fingerprint'").fetchone()
        if old is None or old[0]!=profile_hash:
            with conn:
                conn.execute("UPDATE boards SET due=0 WHERE state='saved'")
                conn.execute("INSERT INTO metadata VALUES('profile_fingerprint',?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",(profile_hash,))
        # The parent worker owns the process lock. Interrupted read-only downloads can restart.
        with conn:
            conn.execute("UPDATE boards SET state='pending' WHERE state='fetching' AND report IS NULL")
        now = time.time()
        rows = (due_boards(conn,now,retry_ids=retry_ids) if retry_ids is not None
                else roster_due_boards(conn,now,roster_only=roster_only))
        pending={};iterator=iter(rows)
        buffer=[]
        flush_at=None
        next_pulse=time.monotonic()+60
        with (ThreadPoolExecutor(max_workers=CATALOG_WORKERS, thread_name_prefix='catalog-fetch') as executor,
              ThreadPoolExecutor(max_workers=worker.MAX_FETCH_WORKERS, thread_name_prefix='catalog-detail') as details):
            def submit():
                if stop.is_set() or time.monotonic()>=deadline-120:
                    return
                identity=next(iterator,None)
                row=conn.execute('SELECT * FROM boards WHERE board_id=?',(identity['board_id'],)).fetchone() if identity else None
                while row is not None:
                    if stop.is_set() or time.monotonic()>=deadline-120:
                        return
                    board=json.loads(row['configuration'])
                    if board.get('disabled') or board['managed_by_legacy']:
                        with conn:
                            conn.execute("UPDATE boards SET state='delegated',due=? WHERE board_id=?",(time.time()+SYNC_SECONDS,row['board_id']))
                        identity=next(iterator,None)
                        row=conn.execute('SELECT * FROM boards WHERE board_id=?',(identity['board_id'],)).fetchone() if identity else None
                        continue
                    if row['report']:
                        try:
                            finish(conn,client,row,deadline,stop)
                        except (requests.RequestException,ValueError,KeyError,TypeError,RuntimeError) as error:
                            failed(conn,client,row,error,profile_hash)
                        identity=next(iterator,None)
                        row=conn.execute('SELECT * FROM boards WHERE board_id=?',(identity['board_id'],)).fetchone() if identity else None
                        continue
                    with conn:
                        conn.execute("UPDATE boards SET state='fetching' WHERE board_id=?",(row['board_id'],))
                    future = executor.submit(_bounded_stage, board, deadline, stop, slots, _listing_stage)
                    pending[future] = (row, board, False)
                    return
            for _ in range(CATALOG_WORKERS):submit()
            while pending:
                if buffer and time.monotonic()>=flush_at:
                    flush_boards(conn,client,buffer,profile_hash,deadline,stop)
                if time.monotonic()>=next_pulse:
                    worker.report_health(client,'catalog','running')
                    next_pulse=time.monotonic()+60
                completed,_=wait(pending,timeout=1,return_when=FIRST_COMPLETED)
                for future in completed:
                    row, board, prepared = pending.pop(future)
                    try:
                        result=future.result()
                        if not stop.is_set() and time.monotonic()<deadline-120:
                            if not prepared:
                                saved=conn.execute('SELECT value FROM metadata WHERE name=?',
                                                   ('acknowledged:'+str(board['id']),)).fetchone()
                                cache=json.loads(saved[0]) if roster_only and saved else {}
                                versions=(cache.get('versions',{}) if cache.get('context',[])[1:]==
                                          [board['fingerprint'],profile_hash] else {})
                                detail = details.submit(_bounded_stage, board, deadline, stop, slots,
                                                        _description_stage, matching, result, versions)
                                pending[detail] = (row, board, True)
                                # Bound the number of retained inventories even when details stall.
                                if len(pending) < CATALOG_WORKERS + worker.MAX_FETCH_WORKERS:
                                    submit()
                                continue
                            if roster_only:
                                if not buffer:
                                    flush_at=time.monotonic()+BATCH_WAIT_SECONDS
                                buffer.append((row,result))
                            else:
                                accept(conn,client,row,result,profile_hash,deadline,stop)
                    except CancelledError:
                        # An unstarted read has no external outcome to reconcile.
                        continue
                    except (requests.RequestException,ValueError,KeyError,TypeError,RuntimeError) as error:
                        if not stop.is_set():
                            failed(conn,client,row,error,profile_hash,listing_failure=not prepared)
                    if len(buffer)==BOARD_BATCH_SIZE:
                        flush_boards(conn,client,buffer,profile_hash,deadline,stop)
                    if len(pending) < CATALOG_WORKERS:
                        submit()
                if stop.is_set():
                    for future in pending:future.cancel()
        if buffer:
            flush_boards(conn,client,buffer,profile_hash,deadline,stop)
        counts=dict(conn.execute('SELECT state,count(*) FROM boards GROUP BY state'))
        if roster_only and retry_ids is None:
            fresh = conn.execute("""
                SELECT count(DISTINCT r.url) FROM boards b JOIN refresh_sources r
                ON r.url=rtrim(json_extract(b.configuration,'$.url'),'/')
                WHERE b.state='saved' AND unixepoch(b.last_success)>=?
            """, (time.time()-ROSTER_REFRESH_SECONDS,)).fetchone()[0]
            counts['fresh_roster_catalog'] = fresh
        logger.info('Catalog queue coverage: %s',json.dumps(counts,sort_keys=True))
        return counts
