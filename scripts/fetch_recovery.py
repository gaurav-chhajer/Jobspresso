"""Durable direct-feed recovery. Only acknowledged transfers advance a company."""

from contextlib import ExitStack, closing
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import csv
import hashlib
import re
import json
import logging
from pathlib import Path
import sqlite3
import time
import uuid

import requests

from backend import career_sources
from backend.job_ingestion import deduplicate, mode_for_source, observation_batches
from scripts import job_text_cache, run_cloud_worker as worker

logger = logging.getLogger(__name__)
STATE_PATH = Path(__file__).resolve().parents[1] / 'data' / 'feed_recovery.db'
REFRESH_SECONDS = 30 * 60
MAX_FEED_BYTES = 64 * 1024 * 1024
MAX_SPOOL_BYTES = 512 * 1024 * 1024
ADDITIVE_RECONCILIATION_SOURCES = frozenset(('wipro', 'jpmorgan', 'pwc', 'bofa', 'salesforce', 'microsoft', 'meta', 'icici', 'abnormal', 'hpe'))


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(endpoint, payload):
    return hashlib.sha256(encode(dict(endpoint=endpoint, payload=payload)).encode()).hexdigest()


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS feeds (
        company_id INTEGER PRIMARY KEY, company TEXT NOT NULL, status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
        payload TEXT, batch_index INTEGER NOT NULL DEFAULT 0, request TEXT, previous_token TEXT,
        last_success REAL, job_count INTEGER, error TEXT NOT NULL DEFAULT '')''')
    return conn


def synchronize(conn, companies):
    if (not isinstance(companies, list) or not 1 <= len(companies) <= worker.MAX_COMPANIES or
            any(not isinstance(c, dict) or type(c.get('id')) is not int or c['id'] <= 0 or
                not isinstance(c.get('fingerprint'), str) or len(c['fingerprint']) != 64 for c in companies) or
            len({c['id'] for c in companies}) != len(companies)):
        raise ValueError('Invalid recovery catalog')
    with conn:
        for company in companies:
            stored = conn.execute('SELECT company FROM feeds WHERE company_id=?', (company['id'],)).fetchone()
            if stored and json.loads(stored['company'])['fingerprint'] != company['fingerprint']:
                conn.execute("UPDATE feeds SET status='pending',attempts=0,due=0,payload=NULL,"
                             "batch_index=0,request=NULL,error='catalog_changed' WHERE company_id=?", (company['id'],))
            conn.execute('''INSERT INTO feeds(company_id,company,status) VALUES(?,?,'pending')
                ON CONFLICT(company_id) DO UPDATE SET company=excluded.company''', (company['id'], encode(company)))
        ids = {c['id'] for c in companies}
        for row in conn.execute('SELECT company_id FROM feeds').fetchall():
            if row['company_id'] not in ids:
                conn.execute("UPDATE feeds SET status='inactive',payload=NULL,request=NULL WHERE company_id=?",
                             (row['company_id'],))
        for company in companies:
            conn.execute("UPDATE feeds SET status='pending',due=0 WHERE company_id=? AND status='inactive'",
                         (company['id'],))


def receipt(client, company_id):
    value = client.call('feed-receipt?company_id=' + str(company_id))
    if 'receipt' not in value:
        raise ValueError('Hosted release does not provide transfer receipts')
    result = value['receipt']
    if result is not None and (not isinstance(result, dict) or
            not isinstance(result.get('token'), str) or len(result['token']) != 32 or
            not isinstance(result.get('digest'), str) or len(result['digest']) != 64 or
            type(result.get('saved')) is not int or result['saved'] < 0):
        raise ValueError('Invalid hosted transfer receipt')
    return result


def yc_roster_jobs(deadline, stop, coverage):
    from backend.yc_career_source import company_listings
    with Path(__file__).with_name('refresh_roster.csv').open(encoding='utf-8', newline='') as stream:
        employers = [(row['company'], row['source'].split('/')[-2]) for row in csv.DictReader(stream)
                     if re.fullmatch(r'https://www\.ycombinator\.com/companies/[a-zA-Z0-9-]{1,200}/jobs',
                                     row['source'])]
    if not employers:
        raise ValueError('Missing YC roster')
    jobs = []
    successful = 0
    with closing(career_sources.Feed('yc', deadline, stop=stop)) as feed:
        for name, slug in employers:
            feed.check_stopped()
            if time.monotonic() >= deadline:
                break
            try:
                rows = company_listings(feed, [], slug, registered_name=name)
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                logger.warning('YC board deferred: slug=%s error=%s', slug, type(error).__name__)
                continue
            if len(jobs) + len(rows) > career_sources.MAX_LISTINGS:
                raise ValueError('YC roster listing limit exceeded')
            jobs.extend(rows)
            successful += 1
    if not successful:
        raise ValueError('No YC employer board verified')
    coverage['complete'] = successful == len(employers)
    logger.info('YC roster verified: %d/%d', successful, len(employers))
    return jobs


def prepare(company, deadline, stop):
    """Download on a source-owned session; never access hosted or SQLite state."""
    if stop.is_set() or time.monotonic() >= deadline - 120:
        raise RuntimeError('Feed preparation stopped before downloading')
    source = company.get('career_source')
    coverage = {'complete': True}
    if source == 'yc':
        jobs = yc_roster_jobs(deadline - 120, stop, coverage)
    elif source in ADDITIVE_RECONCILIATION_SOURCES:
        jobs = career_sources.fetch(source, deadline - 120, coverage=coverage, stop=stop)
    else:
        jobs = (career_sources.fetch(source, deadline - 120, require_complete=True, stop=stop) if source else
                worker._download_company(company, deadline, stop))
    mode = mode_for_source(source)
    jobs = job_text_cache.store_and_slim(deduplicate(jobs, mode))
    envelope = dict(company_id=company['id'], fingerprint=company['fingerprint'], mode=mode)
    endpoint = 'observations' if source in ADDITIVE_RECONCILIATION_SOURCES else 'snapshot'
    # Reserve room for transfer identity before enforcing existing request limits.
    if mode == 'snapshot' and (len(jobs) > worker.MAX_JOBS or
            len(json.dumps(dict(envelope, jobs=jobs), allow_nan=False).encode()) > worker.MAX_BODY_BYTES - 256):
        mode, endpoint = 'observed', 'observations'
        envelope['mode'] = mode
    batches = (list(observation_batches(envelope, jobs, worker.MAX_JOBS, worker.MAX_BODY_BYTES - 256))
               if mode == 'observed' else [dict(envelope, jobs=jobs)])
    serialized = encode(dict(endpoint=endpoint, batches=batches, count=len(jobs), complete=coverage['complete']))
    if len(serialized.encode()) > MAX_FEED_BYTES:
        raise ValueError('Durable feed spool size limit reached')
    return serialized


def prepare_with_slots(company, deadline, stop, slots):
    """Share the established four-download limit with catalog ingestion."""
    acquired=False
    try:
        while not acquired:
            if stop.is_set() or time.monotonic()>=deadline-120:
                raise RuntimeError('Source download cancelled before acquiring a slot')
            acquired=slots.acquire(timeout=1)
        return prepare(company,deadline,stop)
    finally:
        if acquired:
            slots.release()


def prepared_feeds(conn, client, identities, deadline, stop, *, slots=None):
    """Bound downloads/results; the caller alone journals and submits transfers."""
    executor = ThreadPoolExecutor(max_workers=worker.MAX_FETCH_WORKERS, thread_name_prefix='recovery-fetch')
    remaining = iter(identities)
    pending = {}
    next_pulse=time.monotonic()+60

    def submit_next():
        if stop.is_set() or time.monotonic() >= deadline - 120:
            return
        identity = next(remaining, None)
        if identity is None:
            return
        row = conn.execute('SELECT * FROM feeds WHERE company_id=?', (identity['company_id'],)).fetchone()
        previous = row['previous_token']
        future = Future()
        try:
            worker.report_health(client, 'fetch', 'running', row['company_id'])
            if row['payload']:
                future.set_result(None)
            else:
                # Fence before downloading, just as in the sequential recovery path.
                current = receipt(client, row['company_id'])
                previous = current['token'] if current else None
                future = (executor.submit(prepare_with_slots,json.loads(row['company']),deadline,stop,slots)
                          if slots is not None else executor.submit(prepare,json.loads(row['company']),deadline,stop))
        except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as error:
            future.set_exception(error)
        pending[future] = (row, previous)

    try:
        for _ in range(worker.MAX_FETCH_WORKERS):
            submit_next()
        while pending:
            if time.monotonic()>=next_pulse:
                worker.report_health(client,'fetch','running')
                next_pulse=time.monotonic()+60
            completed, _ = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            while completed:
                future = completed.pop()
                row, previous = pending.pop(future)
                yield row, previous, future
                del future
                submit_next()
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        for future, (row, _) in pending.items():
            if not future.cancelled():
                error = future.exception()
                logger.warning('Unjournalled download retained at source: company_id=%s error=%s; recovery remains due',
                               row['company_id'], type(error).__name__ if error else 'coordinator_stopped')


def attempt(conn, client, row, deadline, stop, *, prepared=None):
    company = json.loads(row['company'])
    company_id = company['id']
    payload = json.loads(row['payload']) if row['payload'] else None
    previous = row['previous_token']
    if payload is None:
        if prepared is None:
            current = receipt(client, company_id)
            previous = current['token'] if current else None
            serialized = prepare(company, deadline, stop)
        else:
            serialized, previous = prepared
        payload = json.loads(serialized)
        size = len(serialized.encode())
        used = conn.execute('SELECT coalesce(sum(length(cast(payload AS BLOB))),0) FROM feeds').fetchone()[0]
        if size > MAX_FEED_BYTES or used + size > MAX_SPOOL_BYTES:
            raise ValueError('Durable feed spool size limit reached')
        with conn:
            conn.execute("UPDATE feeds SET payload=?,status='transferring',batch_index=0,request=NULL,previous_token=? WHERE company_id=?",
                         (serialized, previous, company_id))
    index = row['batch_index'] if row['payload'] else 0
    pending = json.loads(row['request']) if row['request'] else None
    for index in range(index, len(payload['batches'])):
        if stop.is_set() or time.monotonic() >= deadline - 120:
            return
        current = receipt(client, company_id)
        if pending is None:
            pending = dict(payload['batches'][index], transfer=dict(
                token=uuid.uuid4().hex, previous=previous))
            with conn:
                conn.execute('UPDATE feeds SET request=? WHERE company_id=?', (encode(pending), company_id))
        expected = digest(payload['endpoint'], pending)
        if current is not None and current['token'] == pending['transfer']['token']:
            reply = current  # Reconcile a committed write whose response was lost.
        else:
            reply = client.call(payload['endpoint'], pending)
        if (reply.get('token') != pending['transfer']['token'] or reply.get('digest') != expected or
                type(reply.get('saved')) is not int or reply['saved'] != len(pending['jobs'])):
            raise ValueError('Job transfer was not fully acknowledged')
        with conn:
            previous = pending['transfer']['token']
            conn.execute('UPDATE feeds SET batch_index=?,request=NULL,previous_token=? WHERE company_id=?',
                         (index + 1, previous, company_id))
        pending = None
    now = time.time()
    complete = payload.get('complete', True)
    with conn:
        conn.execute("UPDATE feeds SET status=?,attempts=0,due=?,payload=NULL,request=NULL,"
                     "batch_index=0,last_success=?,job_count=?,error=? WHERE company_id=?",
                     ('saved' if complete else 'pending', now + REFRESH_SECONDS,
                      now if complete else row['last_success'], payload['count'],
                      '' if complete else 'coverage_incomplete', company_id))
    worker.report_health(client, 'fetch', 'success' if complete else 'failed', company_id, payload['count'],
                         error_code='' if complete else 'coverage_incomplete')
    if complete:
        logger.info('Verified feed save: company_id=%s jobs=%s', company_id, payload['count'])
    else:
        logger.warning('Validated observations saved; coverage incomplete: company_id=%s jobs=%s',
                       company_id, payload['count'])


def run_round(client, deadline, stop, *, path=STATE_PATH, slots=None, roster_only=False):
    """One bounded attempt per due company; the scheduler owns subsequent attempts."""
    worker.report_health(client, 'fetch', 'running')
    with closing(connect(path)) as conn, ExitStack() as cleanup:
        catalog = client.call('companies?roster=1' if roster_only else 'companies')
        if roster_only and catalog.get('roster') is not True:
            raise ValueError('Hosted release did not confirm the refresh roster')
        synchronize(conn, catalog.get('companies'))
        now = time.time()
        # Saved deadlines may have been persisted by a worker with a longer interval.
        # Recover due failures/uncertain transfers before routine saved refreshes.
        # Each company still gets at most one attempt in this bounded round.
        rows = conn.execute("""SELECT company_id FROM feeds WHERE status<>'inactive'
            AND (due<=? OR (status='saved' AND last_success<=?))
            ORDER BY CASE WHEN status IN ('pending','transferring') THEN 0 ELSE 1 END,due,company_id""",
                            (now, now - REFRESH_SECONDS)).fetchall()
        downloads = cleanup.enter_context(closing(prepared_feeds(conn, client, rows, deadline, stop,slots=slots)))
        for row, previous, future in downloads:
            try:
                serialized = future.result()
                attempt(conn, client, row, deadline, stop,
                        prepared=(serialized, previous) if serialized is not None else None)
            except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as error:
                attempts = min(row['attempts'] + 1, 32)
                delay = min(3600, 60 * 2 ** min(attempts - 1, 6))
                # A fenced stale request was definitively rejected before writing.
                # Refresh its catalog/payload next round without carrying network backoff.
                if isinstance(error, worker.HostedInputsChanged):
                    attempts, delay = 0, 0
                response = error.response if isinstance(error, requests.RequestException) else None
                status = (error.status if isinstance(error, worker.HostedOperationError) else
                          response.status_code if response is not None else None)
                code = type(error).__name__ + (':' + str(status) if status else '')
                rejected_payload = (isinstance(error, worker.HostedOperationError) and status == 400 and
                                    conn.execute('SELECT payload IS NOT NULL FROM feeds WHERE company_id=?',
                                                 (row['company_id'],)).fetchone()[0])
                with conn:
                    # A definitive validation rejection cannot succeed unchanged. Refetch on
                    # the next scheduled attempt; uncertain writes retain their exact request.
                    if isinstance(error, worker.HostedInputsChanged) or rejected_payload:
                        conn.execute('UPDATE feeds SET payload=NULL,request=NULL,batch_index=0 WHERE company_id=?',
                                     (row['company_id'],))
                    conn.execute("UPDATE feeds SET status='pending',attempts=?,due=?,error=? WHERE company_id=?",
                                 (attempts, time.time() + delay, code, row['company_id']))
                transferred = rejected_payload or conn.execute(
                    'SELECT payload IS NOT NULL FROM feeds WHERE company_id=?', (row['company_id'],)).fetchone()[0]
                worker.report_health(client, 'fetch', 'failed', row['company_id'],
                                     error_code='transfer_error' if transferred else 'source_error')
                logger.error('Feed remains pending: company_id=%s error=%s retry_seconds=%s attempts=%s',
                             row['company_id'], code, delay, attempts)
            finally:
                # Release consumed results before the coordinator admits another download.
                serialized, future = None, None
        counts = dict(conn.execute('SELECT status,count(*) FROM feeds GROUP BY status').fetchall())
        logger.info('Durable feed coverage: saved=%s pending=%s transferring=%s inactive=%s',
                    counts.get('saved', 0), counts.get('pending', 0), counts.get('transferring', 0), counts.get('inactive', 0))
        incomplete = bool(counts.get('pending', 0) or counts.get('transferring', 0))
        worker.report_health(client, 'fetch', 'failed' if incomplete else 'idle',
                             job_count=counts.get('saved', 0), error_code='worker_error' if incomplete else '')
    return 0
