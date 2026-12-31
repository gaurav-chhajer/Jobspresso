"""Posting text is scored on the PC and never retained in the hosted database.

A stored job keeps a digest of its text plus the two facts that hosted filters
derive from it. The PC caches the text itself under the same digest.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

TEXT_KEYS = ('content', 'description', 'descriptionHtml', 'descriptionPlain', 'descriptionBody',
             'descriptionBodyPlain', 'opening', 'openingPlain', 'additional', 'additionalPlain', 'lists')
DERIVED_KEYS = ('text_digest', 'text_india', 'text_stipend')
# No remaining listing field is allowed to become a second copy of the posting.
MAX_FIELD_BYTES = 2000
MAX_PARTS_BYTES = 512 * 1024
MAX_REQUESTS = 20
REQUEST_LIFETIME = timedelta(hours=1)
FAILED_LIFETIME = timedelta(minutes=10)


class JobTextUnavailable(ValueError):
    """The posting text is not stored here; the message is safe to show."""


def load(raw_json):
    raw = json.loads(raw_json or '{}')
    if not isinstance(raw, dict):
        raise ValueError('Stored job JSON must be an object')
    return raw


def parts(raw):
    """Return the text fields, or an empty mapping when none has content."""
    found = {key: raw[key] for key in TEXT_KEYS if raw.get(key) is not None}
    usable = any(value.strip() if isinstance(value, str) else value for value in found.values())
    return found if usable else {}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def derived(raw):
    return {key: raw[key] for key in DERIVED_KEYS if key in raw}


def _validate_derived(value):
    if not value:
        return
    stipend = value.get('text_stipend')
    if (set(value) != set(DERIVED_KEYS) or not isinstance(value['text_digest'], str) or
            not re.fullmatch(r'[0-9a-f]{64}', value['text_digest']) or type(value['text_india']) is not bool or
            stipend is not None and (type(stipend) is not int or not 0 <= stipend <= 10**15)):
        raise ValueError('Invalid posting text summary')


def slim_raw(raw, location):
    """Replace posting text with its digest and filter facts. Safe to repeat."""
    from backend import pipeline_skeleton as pipeline
    text = parts(raw)
    summary = derived(raw)
    if text:
        listing = {key: value for key, value in raw.items() if key not in DERIVED_KEYS}
        full = json.dumps(listing)
        summary = dict(text_digest=digest(text),
                       text_india=pipeline._admin_india_job_eligible(dict(location=location, raw_json=full)),
                       text_stipend=pipeline.advertised_stipend(full))
    _validate_derived(summary)
    kept = {key: value for key, value in raw.items()
            if key not in TEXT_KEYS and key not in DERIVED_KEYS and
            len(json.dumps(value).encode()) <= MAX_FIELD_BYTES}
    return dict(kept, **summary)


def slim_job(job):
    return dict(job, raw_json=slim_raw(job['raw_json'], job.get('location')))


def with_parts(job, value):
    """Return a job row carrying text for one evaluation; callers never store it."""
    return dict(job, raw_json=json.dumps(dict(load(job['raw_json']), **value)))


def supplied(job, value):
    """Accept worker text only when it is exactly the text this row describes."""
    raw = load(job['raw_json'])
    if parts(raw):
        return job
    if not isinstance(value, dict) or set(value) - set(TEXT_KEYS) or digest(value) != raw.get('text_digest'):
        raise ValueError('Result requires the current posting text')
    return with_parts(job, value)


def _expire(conn, now):
    conn.execute('''DELETE FROM job_text_requests WHERE requested_at<=?
        OR (status='failed' AND requested_at<=?)''',
        ((now - REQUEST_LIFETIME).isoformat(), (now - FAILED_LIFETIME).isoformat()))


def for_action(conn, job):
    """Text for a user action: stored, briefly delivered by the PC, or requested now."""
    if parts(load(job['raw_json'])):
        return dict(job)
    now = datetime.now(timezone.utc)
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        _expire(conn, now)
        row = conn.execute('SELECT status,text_json FROM job_text_requests WHERE job_id=?', (job['id'],)).fetchone()
        if row is None:
            if conn.execute('SELECT count(*) FROM job_text_requests').fetchone()[0] >= MAX_REQUESTS:
                # Delivered text is only a convenience copy, so the oldest makes room.
                conn.execute('''DELETE FROM job_text_requests WHERE job_id IN (
                    SELECT job_id FROM job_text_requests ORDER BY status='pending',requested_at LIMIT 1)''')
            conn.execute("INSERT INTO job_text_requests(job_id,requested_at,status) VALUES(?,?,'pending')",
                         (job['id'], now.isoformat()))
    if row is not None and row['status'] == 'ready':
        return with_parts(job, json.loads(row['text_json']))
    if row is not None and row['status'] == 'failed':
        raise JobTextUnavailable('The job description could not be retrieved. Open the original posting instead.')
    raise JobTextUnavailable('Fetching the job description. Try again in about a minute; '
                             'this needs the Jobspresso worker PC to be on.')


def register_routes(routes, connection):
    from backend.cloud_worker import body, positive_id

    @routes.get('/job-text')
    def pending_text():
        conn = connection()
        rows = conn.execute('''SELECT j.* FROM job_text_requests r JOIN jobs j ON j.id=r.job_id
            WHERE r.status='pending' AND r.requested_at>? ORDER BY r.requested_at LIMIT 5''',
            ((datetime.now(timezone.utc) - REQUEST_LIFETIME).isoformat(),)).fetchall()
        return {'jobs': [dict(row) for row in rows]}

    @routes.post('/job-text')
    def deliver_text():
        data = body()
        if set(data) != {'job_id', 'parts'}:
            raise ValueError('Invalid posting text delivery')
        job_id, value = positive_id(data['job_id']), data['parts']
        if value is not None and (not isinstance(value, dict) or set(value) - set(TEXT_KEYS) or not parts(value) or
                                  len(json.dumps(value).encode()) > MAX_PARTS_BYTES):
            raise ValueError('Invalid posting text')
        conn = connection()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            _expire(conn, datetime.now(timezone.utc))
            saved = conn.execute("UPDATE job_text_requests SET status=?,text_json=? WHERE job_id=? AND status='pending'",
                                 ('failed' if value is None else 'ready',
                                  None if value is None else json.dumps(value), job_id)).rowcount
        return {'saved': bool(saved)}
