"""Authenticated, paginated catalog work and quota-bounded eligible-job ingestion."""
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from flask import request

from backend import ats_board_catalog, pipeline_skeleton as pipeline, role_titles, store
from scripts import run_pipeline

PAGE_SIZE = 100
BOARD_BATCH_SIZE = 16
MAX_PROFILES = 1000
# Leave room for all-board metadata, indexes, backup and SQLite journals within
# the measured 512 MiB account quota. Pending payloads remain durable locally.
MAX_CATALOG_JOB_BYTES = 16 * 1024 * 1024
MAX_LISTINGS = 50000
ERROR_CODES = frozenset(('', 'network_error','http_error','source_invalid','configuration_required',
                         'coverage_incomplete','capacity_exceeded'))


class CatalogStorageFull(ValueError):
    """Retain local durable work rather than exhausting hosted SQLite storage."""


class CatalogPaused(ValueError):
    """A user disabled direct fetching after the source download began."""


def identity(row):
    return {key:row[key] for key in ('id','platform','company_name','url')}


def guard_storage(conn, company_id, jobs):
    board=conn.execute('SELECT a.*,c.discovery_only FROM companies c JOIN ats_board_catalog a ON a.id=c.catalog_board_id WHERE c.id=?',
                       (company_id,)).fetchone()
    if board is None:
        return
    if board['discovery_only']:
        raise CatalogPaused('Catalog direct fetching was disabled')
    for job in jobs:
        raw=job['raw_json']
        if (raw.get('catalog_platform')!=board['platform'] or raw.get('catalog_board_url')!=board['url'] or
                not isinstance(raw.get('descriptionHtml'),str) or not raw['descriptionHtml'].strip() or
                len(raw['descriptionHtml'])>250000):
            raise ValueError('Catalog job lacks verified board identity or full description')
    total=conn.execute('SELECT coalesce(sum(length(cast(j.raw_json AS BLOB))),0) FROM jobs j JOIN companies c ON c.id=j.company_id WHERE c.catalog_board_id IS NOT NULL').fetchone()[0]
    previous={}
    identifiers=[job['external_id'] for job in jobs]
    for offset in range(0,len(identifiers),500):
        batch=identifiers[offset:offset+500]
        previous.update(conn.execute('SELECT external_id,length(cast(raw_json AS BLOB)) FROM jobs WHERE company_id=? AND external_id IN ('+
                                     ','.join('?' for _ in batch)+')',(company_id,*batch)).fetchall())
    delta=sum(len(json.dumps(job['raw_json']).encode('utf-8'))-previous.get(job['external_id'],0) for job in jobs)
    if total+delta>MAX_CATALOG_JOB_BYTES:
        raise CatalogStorageFull('Catalog job storage budget reached')


def register_routes(routes, connection, database):
    from backend.cloud_worker import body, fingerprint, positive_id
    database=Path(database)

    @routes.errorhandler(CatalogStorageFull)
    def full(error):
        return {'error':'Catalog storage budget reached; durable local work retained'},507

    @routes.errorhandler(CatalogPaused)
    def paused(error):
        return {'error':'Catalog direct fetching is disabled'},409

    @routes.get('/catalog-boards')
    def boards():
        after=store.integer(request.args.get('after','0'),0,2147483647)
        conn=connection()
        roster=store.integer(request.args.get('roster','0'),0,1)
        sources=json.dumps(sorted(ats_board_catalog.ROSTER_SOURCES)) if roster else '[]'
        rows=conn.execute('''SELECT a.*,c.active AS company_active,c.discovery_only AS company_discovery,c.catalog_board_id AS managed_id,
            h.state AS health_state,h.updated_at AS health_updated,h.error_code AS health_error,
            r.saved AS receipt_saved,r.saved_at AS receipt_at
            FROM ats_board_catalog a LEFT JOIN companies c ON c.id=a.company_id
            LEFT JOIN worker_health h ON h.company_id=c.id AND h.worker='fetch'
            LEFT JOIN feed_transfer_receipts r ON r.company_id=c.id
            WHERE a.id>? AND (?=0 OR rtrim(a.url,'/') IN (SELECT value FROM json_each(?)))
            ORDER BY a.id LIMIT ?''',(after,roster,sources,PAGE_SIZE)).fetchall()
        result=[]
        for row in rows:
            value=dict(row)
            value={key:value[key] for key in ('id','platform','company_name','url','company_id','reported_job_count')}
            value['fingerprint']=fingerprint(identity(row))
            value['managed_by_legacy']=False
            if row['company_id'] is not None:
                value['disabled']=not bool(row['company_active']) or bool(row['company_discovery'])
                value['managed_by_legacy']=row['managed_id'] is None
                if value['managed_by_legacy']:
                    value['legacy_health']=dict(state=row['health_state'],updated_at=row['health_updated'],error_code=row['health_error']) if row['health_state'] else None
                    value['legacy_receipt']=dict(saved=row['receipt_saved'],saved_at=row['receipt_at']) if row['receipt_at'] else None
            result.append(value)
        payload=dict(boards=result,next=rows[-1]['id'] if len(rows)==PAGE_SIZE else None)
        if after==0:
            payload['total']=conn.execute("""SELECT count(*) FROM ats_board_catalog
                WHERE ?=0 OR rtrim(url,'/') IN (SELECT value FROM json_each(?))""",(roster,sources)).fetchone()[0]
        return payload

    @routes.get('/catalog-profiles')
    def profiles():
        after=store.integer(request.args.get('after','0'),0,2147483647)
        conn=connection()
        rows=conn.execute("SELECT u.id,u.resume_text,u.preferences_json FROM users u JOIN accounts a ON a.user_id=u.id WHERE u.id>? AND u.active=1 AND a.email_verified=1 AND trim(u.resume_text)<>'' ORDER BY u.id LIMIT 10",(after,)).fetchall()
        result=[]
        for row in rows:
            profile=role_titles.current(conn,row)
            if profile is None or profile['status']!='ready':
                continue
            user=pipeline.account_filtering_user(conn,role_titles.filtering_user(row,profile))
            settings=conn.execute('SELECT subscriptions_configured FROM user_settings WHERE user_id=?',(row['id'],)).fetchone()
            selected=bool(settings and settings[0])
            subscriptions=[r[0] for r in conn.execute('SELECT company_id FROM company_subscriptions WHERE user_id=? LIMIT 1001',(row['id'],))] if selected else []
            if len(subscriptions)>1000:
                raise ValueError('Catalog subscription profile exceeds its bound')
            result.append(dict(user={key:user[key] for key in ('id','preferences_json','_admin_india_only')},
                               profile=dict(status='ready',families=[dict(family=f['family'],aliases=f['aliases']) for f in profile['families']]),
                               selected=selected,company_ids=subscriptions,fingerprint=fingerprint(dict(row))))
        payload=dict(profiles=result,next=rows[-1]['id'] if len(rows)==10 else None)
        if len(json.dumps(payload).encode())>2*1024*1024:
            raise ValueError('Catalog profile response exceeds transfer bound')
        return payload

    @routes.post('/catalog-activate')
    def activate():
        return activate_one(body())

    def activate_one(data):
        board_id=positive_id(data.get('board_id'))
        count=data.get('listing_count')
        if type(count) is not int or not 0<=count<=MAX_LISTINGS:
            raise ValueError('Invalid verified catalog listing count')
        conn=connection()
        with run_pipeline.exclusive_cycle(database.parent/'pipeline.lock'),conn:
            conn.execute('BEGIN IMMEDIATE')
            board=conn.execute('SELECT * FROM ats_board_catalog WHERE id=?',(board_id,)).fetchone()
            if board is None or data.get('fingerprint')!=fingerprint(identity(board)):
                return {'error':'Catalog board inputs changed'},409
            ats_board_catalog.board_url(board['platform'],board['url'])
            company_id=board['company_id']
            if company_id is None:
                slug=urlsplit(board['url']).path.strip('/')
                candidates=conn.execute('''SELECT id,ats_type,board_slug,career_source FROM companies
                    WHERE catalog_board_id IS NULL AND (career_source IS NOT NULL OR (ats_type=? AND board_slug=?))''',
                    (board['platform'],slug))
                existing=ats_board_catalog._existing_company(dict(board),ats_board_catalog._company_keys(conn,candidates))
                if existing is not None:
                    company_id=existing
                else:
                    company_id=conn.execute('INSERT INTO companies(name,ats_type,board_slug,catalog_board_id,active,discovery_only) VALUES(?,?,?,?,1,0)',
                                            (board['company_name'],board['platform'],board['url'],board_id)).lastrowid
                conn.execute('UPDATE ats_board_catalog SET company_id=? WHERE id=?',(company_id,board_id))
            company=conn.execute('SELECT id,name,ats_type,board_slug,career_source FROM companies WHERE id=?',(company_id,)).fetchone()
            flags=conn.execute('SELECT active,discovery_only,catalog_board_id FROM companies WHERE id=?',(company_id,)).fetchone()
            return dict(company=dict(company,fingerprint=fingerprint(dict(company))),
                        disabled=not bool(flags['active']) or bool(flags['discovery_only']),managed_by_legacy=flags['catalog_board_id'] is None)

    @routes.post('/catalog-report')
    def report():
        return report_one(body())

    def report_one(data):
        board_id=positive_id(data.get('board_id'))
        state=data.get('state')
        if state not in ('verified','failed','unavailable','configuration_required') or data.get('error_code') not in ERROR_CODES:
            raise ValueError('Invalid catalog report state')
        counts=[data.get(key) for key in ('listing_count','eligible_count','saved_count')]
        if (any(type(value) is not int or not 0<=value<=MAX_LISTINGS for value in counts) or
                not counts[2]<=counts[1]<=counts[0] or
                state=='verified' and (counts[2]!=counts[1] or data['error_code']!='') or
                state!='verified' and not data['error_code']):
            raise ValueError('Catalog report does not account for its jobs')
        fetched=data.get('fetched_at')
        if not isinstance(fetched,str) or len(fetched)>40:
            raise ValueError('Invalid catalog fetch timestamp')
        stamp=datetime.fromisoformat(fetched)
        now=datetime.now(timezone.utc)
        if stamp.tzinfo is None or stamp.utcoffset() is None or not now-timedelta(days=365)<=stamp<=now+timedelta(minutes=1):
            raise ValueError('Catalog fetch timestamp is outside its bound')
        fetched=stamp.astimezone(timezone.utc).isoformat()
        profile=data.get('profile_fingerprint','')
        if not isinstance(profile,str) or profile and not re.fullmatch(r'[0-9a-f]{64}',profile):
            raise ValueError('Invalid catalog profile fingerprint')
        inventory=data.get('inventory_digest','')
        if (not isinstance(inventory,str) or inventory and not re.fullmatch(r'[0-9a-f]{64}',inventory) or
                state=='verified' and not inventory):
            raise ValueError('Invalid verified catalog inventory digest')
        conn=connection()
        with run_pipeline.exclusive_cycle(database.parent/'pipeline.lock'),conn:
            conn.execute('BEGIN IMMEDIATE')
            board=conn.execute('SELECT * FROM ats_board_catalog WHERE id=?',(board_id,)).fetchone()
            if board is None or data.get('fingerprint')!=fingerprint(identity(board)):
                return {'error':'Catalog board inputs changed'},409
            previous=conn.execute('SELECT fetched_at FROM ats_board_ingestion WHERE board_id=?',(board_id,)).fetchone()
            if previous and previous[0]>fetched:
                return {'error':'Newer catalog observation exists'},409
            conn.execute('''INSERT INTO ats_board_ingestion(board_id,state,fetched_at,updated_at,last_success_at,
                listing_count,eligible_count,saved_count,error_code,profile_fingerprint,inventory_digest) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(board_id) DO UPDATE SET state=excluded.state,fetched_at=excluded.fetched_at,
                updated_at=excluded.updated_at,last_success_at=coalesce(excluded.last_success_at,ats_board_ingestion.last_success_at),
                listing_count=excluded.listing_count,eligible_count=excluded.eligible_count,saved_count=excluded.saved_count,
                error_code=excluded.error_code,profile_fingerprint=excluded.profile_fingerprint,inventory_digest=excluded.inventory_digest''',
                (board_id,state,fetched,now.isoformat(),fetched if state=='verified' else None,*counts,data['error_code'],profile,inventory))
        return {'saved':True}

    @routes.post('/catalog-batch')
    def batch():
        data = body()
        operation = data.get('operation')
        items = data.get('items')
        if (operation not in ('activate', 'report') or not isinstance(items, list)
                or not 1 <= len(items) <= BOARD_BATCH_SIZE):
            raise ValueError('Invalid catalog batch')
        results = []
        for item in items:
            # Each board retains the same transaction and input fences as a single call.
            try:
                if not isinstance(item, dict):
                    raise ValueError('Invalid board item')
                result = activate_one(item) if operation == 'activate' else report_one(item)
            except ValueError:
                results.append(dict(status=400))
                continue
            if isinstance(result, tuple):
                results.append(dict(status=result[1]))
                continue
            if operation == 'activate' and not result['disabled'] and not result['managed_by_legacy']:
                page = open_page(item['board_id'], 0)
                if isinstance(page, dict):
                    result['active_ids'] = [job['external_id'] for job in page['jobs']]
            if operation == 'report':
                page = open_page(item['board_id'], 0)
                if isinstance(page, tuple):
                    results.append(dict(status=page[1]))
                    continue
                if len(page['jobs']) <= 25:
                    result['page'] = page
            results.append(dict(status=200, board_id=item['board_id'], result=result))
        return dict(results=results)

    @routes.get('/catalog-open-jobs')
    def open_jobs():
        board_id=store.integer(request.args.get('board_id',''),1,2147483647)
        after=store.integer(request.args.get('after','0'),0,2147483647)
        return open_page(board_id, after)

    def open_page(board_id, after):
        conn=connection()
        board=conn.execute('SELECT a.company_id,c.catalog_board_id FROM ats_board_catalog a LEFT JOIN companies c ON c.id=a.company_id WHERE a.id=?',(board_id,)).fetchone()
        if board is None or board['catalog_board_id']!=board_id:
            return {'error':'Catalog board is not owned by this worker'},409
        rows=conn.execute('SELECT id,external_id FROM jobs WHERE company_id=? AND is_active=1 AND id>? ORDER BY id LIMIT 500',
                          (board['company_id'],after)).fetchall()
        return dict(jobs=[dict(row) for row in rows],next=rows[-1]['id'] if len(rows)==500 else None)

    @routes.post('/catalog-retire')
    def retire():
        data=body()
        board_id=positive_id(data.get('board_id'))
        identifiers=data.get('external_ids')
        if (not isinstance(identifiers,list) or len(identifiers)>500 or
                any(not isinstance(value,str) or not value or len(value)>300 for value in identifiers) or
                len(set(identifiers))!=len(identifiers)):
            raise ValueError('Invalid catalog retirement batch')
        conn=connection()
        with run_pipeline.exclusive_cycle(database.parent/'pipeline.lock'),conn:
            conn.execute('BEGIN IMMEDIATE')
            board=conn.execute('SELECT * FROM ats_board_catalog WHERE id=?',(board_id,)).fetchone()
            proof=conn.execute("SELECT fetched_at,inventory_digest FROM ats_board_ingestion WHERE board_id=? AND state='verified'",(board_id,)).fetchone()
            managed=conn.execute('SELECT catalog_board_id FROM companies WHERE id=?',(board['company_id'],)).fetchone() if board else None
            if (board is None or managed is None or managed[0]!=board_id or
                    data.get('fingerprint')!=fingerprint(identity(board)) or proof is None or
                    data.get('fetched_at')!=proof['fetched_at'] or
                    data.get('inventory_digest')!=proof['inventory_digest']):
                return {'error':'Catalog retirement proof changed'},409
            changed=0
            if identifiers:
                changed=conn.execute('UPDATE jobs SET is_active=0 WHERE company_id=? AND is_active=1 AND external_id IN ('+
                                     ','.join('?' for _ in identifiers)+')',(board['company_id'],*identifiers)).rowcount
        return {'retired':changed}
