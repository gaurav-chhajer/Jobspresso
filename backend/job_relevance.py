"""Private, fingerprinted MiniLM shortlist and leased Qwen reranking work.

Reading a view never loads a model or creates work. Only the authenticated PC
worker claims tasks; every result is fenced against current eligibility/inputs.
"""

import hashlib
import heapq
import json
import math
import secrets
import time
from datetime import datetime, timedelta, timezone

from backend import pipeline_skeleton as pipeline, similarity, store

TOP_K = 10
PAGE_SIZE = 20
LEASE_SECONDS = 600
REFRESH_INTERVAL = timedelta(days=1)
MODEL_VERSION = 'qwen-small-4fb4e0c-fp32-prompt-v1-3072'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def snapshot_identity(conn, user):
    user_id = user['id']
    settings = store.settings(conn, user_id)
    subscriptions = [row[0] for row in conn.execute(
        'SELECT company_id FROM company_subscriptions WHERE user_id=? ORDER BY company_id', (user_id,))]
    filtering = pipeline.account_filtering_user(conn, {key: user[key] for key in ('id', 'resume_text', 'preferences_json')})
    return digest(dict(filtering=filtering, scope=settings['subscriptions_configured'],
                       subscriptions=subscriptions, model=MODEL_VERSION,
                       embedding=similarity.MODEL_REVISION, scoring=similarity.SCORING_VERSION))


def snapshot(conn, user, *, deadline=None, cpu_deadline=None):
    """Stream the catalogue in bounded batches; retain only the best twenty."""
    user = {key: user[key] for key in ('id', 'resume_text', 'preferences_json')}
    filtering = pipeline.account_filtering_user(conn, user)
    identity = digest(dict(user=user, filtering=dict(filtering), model=MODEL_VERSION,
                           embedding=similarity.MODEL_REVISION, scoring=similarity.SCORING_VERSION))
    catalogue = hashlib.sha256(identity.encode())
    query = '''SELECT j.*,c.name AS company_name,s.resume_hash,s.job_hash,
        s.preferences_hash,s.model_revision,s.scoring_version,s.rank_score
        FROM jobs j JOIN companies c ON c.id=j.company_id
        LEFT JOIN local_similarity s ON s.job_id=j.id AND s.user_id=?
        WHERE j.id>? AND j.is_active=1 AND c.active=1
        AND (NOT EXISTS(SELECT 1 FROM user_settings WHERE user_id=? AND subscriptions_configured=1)
        OR EXISTS(SELECT 1 FROM company_subscriptions WHERE user_id=? AND company_id=c.id))
        ORDER BY j.id LIMIT 128'''
    total, indexed, best = 0, 0, []
    resume_hash = similarity.text_hash(user['resume_text'])
    preferences_hash = similarity.text_hash(user['preferences_json'])
    after = 0
    while True:
        if ((deadline is not None and time.monotonic() >= deadline)
                or (cpu_deadline is not None and time.process_time() >= cpu_deadline)):
            raise TimeoutError('Relevance catalogue scan exceeded its deadline')
        batch = conn.execute(query, (user['id'], after, user['id'], user['id'])).fetchall()
        if not batch:
            break
        after = batch[-1]['id']
        for row in pipeline.filter_jobs_for_user(batch, filtering):
            job = dict(row)
            total += 1
            job_hash = similarity.job_hash(job)
            catalogue.update(digest([job['id'], job_hash]).encode())
            if (job['resume_hash'], job['job_hash'], job['preferences_hash'], job['model_revision'],
                    job['scoring_version']) != (resume_hash, job_hash, preferences_hash,
                                                similarity.MODEL_REVISION, similarity.SCORING_VERSION):
                continue
            indexed += 1
            item = dict(job_id=job['id'], title=job['title'], company_name=job['company_name'],
                        location=job['location'], url=store.safe_url(job['url']),
                        initial_score=job['rank_score'], input_hash=digest([identity, job_hash]))
            entry = (job['rank_score'], -job['id'], item)
            heapq.heappush(best, entry)
            if len(best) > PAGE_SIZE:
                heapq.heappop(best)
    items = [entry[2] for entry in sorted(best, reverse=True)]
    fingerprint = digest([catalogue.hexdigest(), [(x['job_id'], x['input_hash']) for x in items[:TOP_K]]])
    return with_results(conn, user, dict(eligible=total, indexed=indexed,
                                        fingerprint=fingerprint, items=items, model_version=MODEL_VERSION))


def with_results(conn, user, state):
    items = state['items']
    total, indexed, fingerprint = state['eligible'], state['indexed'], state['fingerprint']
    # The published list can already have been sorted by deeper review. Rebuild
    # the initial order before applying any results that arrived since publication.
    items.sort(key=lambda item: (-item['initial_score'], item['job_id']))
    completed = 0
    for index, item in enumerate(items):
        result = conn.execute('''SELECT score FROM relevance_results WHERE user_id=? AND job_id=?
            AND input_hash=? AND model_version=?''',
            (user['id'], item['job_id'], item['input_hash'], MODEL_VERSION)).fetchone() if index < TOP_K else None
        item['relevance_score'] = result['score'] if result else None
        completed += int(result is not None)
    target = min(TOP_K, len(items))
    task = conn.execute('SELECT * FROM relevance_tasks WHERE user_id=? AND fingerprint=? AND model_version=?',
                        (user['id'], fingerprint, MODEL_VERSION)).fetchone()
    status = ('resume_required' if not user['resume_text'].strip() else 'empty' if not total else
              'indexing' if indexed < total else 'complete' if completed == target else
              'failed' if task and task['status'] == 'failed' else 'reranking' if task else 'waiting')
    # Never mix two numeric scales: Qwen sorts only within the fixed top-ten shortlist.
    if completed == target and target:
        items[:target] = sorted(items[:target], key=lambda x: (-x['relevance_score'], x['job_id']))
    return dict(state, status=status, completed=completed, target=target)


def published_snapshot(conn, user, *, allow_preview=False):
    row = conn.execute('''SELECT summary_json,
        revision=(SELECT revision FROM relevance_catalog_revision WHERE id=1) AS current
        FROM relevance_snapshots WHERE user_id=? AND identity=?''',
        (user['id'], snapshot_identity(conn, user))).fetchone()
    items = []
    if row:
        state = json.loads(row['summary_json'])
        if row['current']:
            return with_results(conn, user, state)
        # A catalog update outside this shortlist need not invalidate the
        # candidates. Reject changed or closed postings before using the batch.
        profile = {key: user[key] for key in ('id', 'resume_text', 'preferences_json')}
        filtering = pipeline.account_filtering_user(conn, profile)
        identity = digest(dict(user=profile, filtering=filtering, model=MODEL_VERSION,
                               embedding=similarity.MODEL_REVISION, scoring=similarity.SCORING_VERSION))
        for item in state['items']:
            job = conn.execute('''SELECT j.*,c.name AS company_name,s.rank_score,s.model_revision,s.scoring_version
                FROM jobs j JOIN companies c ON c.id=j.company_id
                JOIN local_similarity s ON s.job_id=j.id AND s.user_id=?
                WHERE j.id=? AND j.is_active=1 AND c.active=1''',
                (user['id'], item['job_id'])).fetchone()
            if (job and digest([identity, similarity.job_hash(job)]) == item['input_hash']
                    and item['company_name'] == job['company_name']
                    and (job['rank_score'], job['model_revision'], job['scoring_version']) ==
                    (item['initial_score'], similarity.MODEL_REVISION, similarity.SCORING_VERSION)):
                items.append(dict(item, url=store.safe_url(job['url'])))
        if state['items'] and len(items) == len(state['items']):
            return with_results(conn, user, dict(state, items=items))
    if allow_preview and not items and user['resume_text'].strip():
        filtering = pipeline.account_filtering_user(conn, user)
        candidates = conn.execute('''SELECT j.*,c.name AS company_name,s.job_hash
            FROM local_similarity s JOIN jobs j ON j.id=s.job_id JOIN companies c ON c.id=j.company_id
            WHERE s.user_id=? AND s.resume_hash=? AND s.preferences_hash=?
            AND s.model_revision=? AND s.scoring_version=? AND j.is_active=1 AND c.active=1
            AND (NOT EXISTS(SELECT 1 FROM user_settings WHERE user_id=s.user_id AND subscriptions_configured=1)
                 OR EXISTS(SELECT 1 FROM company_subscriptions WHERE user_id=s.user_id AND company_id=c.id))
            ORDER BY s.rank_score DESC,s.job_id LIMIT ?''',
            (user['id'], similarity.text_hash(user['resume_text']), similarity.text_hash(user['preferences_json']),
             similarity.MODEL_REVISION, similarity.SCORING_VERSION, PAGE_SIZE)).fetchall()
        items = [dict(job_id=job['id'], title=job['title'], company_name=job['company_name'],
                      location=job['location'], url=store.safe_url(job['url']), relevance_score=None)
                 for job in pipeline.filter_jobs_for_user(candidates, filtering)
                 if similarity.job_hash(job) == job['job_hash']]
    return dict(status='refreshing' if user['resume_text'].strip() else 'resume_required',
                items=items if allow_preview else [], eligible=0, indexed=0, completed=0, target=0)


def publish_snapshot(conn, user, *, deadline=None, cpu_deadline=None, scheduled=False):
    identity = snapshot_identity(conn, user)
    revision = conn.execute('SELECT revision FROM relevance_catalog_revision WHERE id=1').fetchone()[0]
    previous = conn.execute('''SELECT revision, json_extract(summary_json,'$.published_at') AS published_at
        FROM relevance_snapshots WHERE user_id=? AND identity=?''', (user['id'], identity)).fetchone()
    now = datetime.now(timezone.utc)
    if previous:
        if previous['revision'] == revision:
            return False
        if scheduled and previous['published_at'] and now - datetime.fromisoformat(previous['published_at']) < REFRESH_INTERVAL:
            return False
    state = snapshot(conn, user, deadline=deadline, cpu_deadline=cpu_deadline)
    state['published_at'] = now.isoformat()
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT id,resume_text,preferences_json FROM users WHERE id=? AND active=1',
                               (user['id'],)).fetchone()
        if current is None or snapshot_identity(conn, current) != identity:
            return False
        saved = conn.execute('''INSERT INTO relevance_snapshots VALUES(?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET identity=excluded.identity,
            revision=excluded.revision,summary_json=excluded.summary_json
            WHERE relevance_snapshots.revision<=excluded.revision''',
            (user['id'], identity, revision, json.dumps(state)))
    return saved.rowcount == 1


def register_worker(routes, connection):
    from backend import cloud_worker

    @routes.post('/relevance/claim')
    def claim():
        data = cloud_worker.body()
        if set(data) != {'after', 'model_version'} or data['model_version'] != MODEL_VERSION:
            raise ValueError('Invalid relevance contract')
        after = store.integer(str(data['after']), 0, 2147483647)
        conn = connection()
        now = datetime.now(timezone.utc)
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            user = conn.execute('''SELECT u.id,u.resume_text,u.preferences_json FROM users u
                JOIN accounts a ON a.user_id=u.id WHERE u.id>? AND u.active=1
                AND a.email_verified=1 AND trim(u.resume_text)<>'' ORDER BY u.id LIMIT 1''', (after,)).fetchone()
            if user is None:
                return {'next': None, 'work': None}
            state = published_snapshot(conn, user)
            task = conn.execute('SELECT * FROM relevance_tasks WHERE user_id=?', (user['id'],)).fetchone()
            if state['status'] in ('refreshing', 'indexing', 'empty', 'complete', 'failed') or (
                    task and task['fingerprint'] == state['fingerprint'] and task['status'] == 'running'
                    and task['lease_until'] > now.isoformat()):
                return {'next': user['id'], 'work': None}
            token = secrets.token_hex(32)
            conn.execute('''INSERT INTO relevance_tasks VALUES(?,?,?,'running',?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET fingerprint=excluded.fingerprint,
                model_version=excluded.model_version,status=excluded.status,token=excluded.token,
                lease_until=excluded.lease_until,updated_at=excluded.updated_at''',
                (user['id'], state['fingerprint'], MODEL_VERSION, token,
                 (now + timedelta(seconds=LEASE_SECONDS)).isoformat(), now.isoformat()))
            items = []
            for item in state['items'][:TOP_K]:
                if item['relevance_score'] is None:
                    job = conn.execute('SELECT * FROM jobs WHERE id=?', (item['job_id'],)).fetchone()
                    # The PC supplies the posting text from its own cache.
                    items.append(dict(job_id=item['job_id'], title=job['title'], job=dict(job)))
            payload = dict(user_id=user['id'], resume=user['resume_text'], token=token,
                           fingerprint=state['fingerprint'], model_version=MODEL_VERSION, items=items)
            if len(json.dumps(payload).encode()) > cloud_worker.MAX_BODY_BYTES - 1024:
                raise ValueError('Relevance input exceeds transfer limit')
        return {'next': user['id'], 'work': payload}

    @routes.post('/relevance/result')
    def save():
        data = cloud_worker.body()
        if set(data) != {'user_id', 'token', 'fingerprint', 'model_version', 'results', 'failed'}:
            raise ValueError('Invalid relevance result fields')
        user_id = cloud_worker.positive_id(data['user_id'])
        if type(data['failed']) is not bool or not isinstance(data['results'], list) or len(data['results']) > TOP_K:
            raise ValueError('Invalid relevance result')
        conn = connection()
        now = datetime.now(timezone.utc).isoformat()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            task = conn.execute('SELECT * FROM relevance_tasks WHERE user_id=?', (user_id,)).fetchone()
            user = cloud_worker.eligible_user(conn, user_id)
            if (not task or not user or task['token'] != data['token'] or task['lease_until'] <= now
                    or task['fingerprint'] != data['fingerprint'] or data['model_version'] != MODEL_VERSION
                    or task['model_version'] != MODEL_VERSION):
                return {'error': 'Relevance ownership changed'}, 409
            state = published_snapshot(conn, user)
            if state.get('fingerprint') != data['fingerprint']:
                return {'error': 'Relevance inputs changed'}, 409
            allowed = {x['job_id']: x for x in state['items'][:TOP_K]}
            seen = set()
            for value in data['results']:
                if not isinstance(value, dict) or set(value) != {'job_id', 'score'}:
                    raise ValueError('Invalid reranking fields')
                job_id = cloud_worker.positive_id(value['job_id'])
                score = value['score']
                if (job_id not in allowed or job_id in seen or type(score) not in (int, float)
                        or not math.isfinite(score) or not 0 <= score <= 1):
                    raise ValueError('Invalid reranking score')
                seen.add(job_id)
            expected = {x['job_id'] for x in allowed.values() if x['relevance_score'] is None}
            complete = expected.issubset(seen)
            for value in data['results']:
                conn.execute('''INSERT INTO relevance_results VALUES(?,?,?,?,?,?)
                    ON CONFLICT(user_id,job_id) DO UPDATE SET input_hash=excluded.input_hash,
                    model_version=excluded.model_version,score=excluded.score,updated_at=excluded.updated_at''',
                    (user_id, value['job_id'], allowed[value['job_id']]['input_hash'], MODEL_VERSION, value['score'], now))
            conn.execute('UPDATE relevance_tasks SET status=?,updated_at=?,lease_until=? WHERE user_id=?',
                         ('failed' if data['failed'] else 'complete' if complete else 'running', now,
                          (datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS)).isoformat(), user_id))
        return {'saved': True}
