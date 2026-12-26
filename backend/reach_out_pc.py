"""Hosted queue and accounting for Reach Out calls made by the PC worker."""

from datetime import datetime, timedelta, timezone
import re
import uuid

from flask import current_app, jsonify, request

from backend import prospeo_contacts, reach_out_packs as packs


QUEUE_LIFETIME = timedelta(minutes=4)
CLAIM_LIFETIME = timedelta(minutes=3)
RECEIPT_LIFETIME = timedelta(days=7)
MAX_QUEUED = 24
TOKEN = re.compile(r'[a-f0-9]{32}')
EXHAUSTED = 'prospeo_credits_exhausted'
PROVIDER_ERRORS = frozenset(prospeo_contacts.ERROR_CODES.values()) | {
    'prospeo_rate_limit', 'prospeo_invalid_response', 'provider_transport',
}


def utc_now():
    return datetime.now(timezone.utc)


def expire(conn, stamp):
    conn.execute("""UPDATE reach_out_pc_lookups SET status='failed',
        error_code=CASE status WHEN 'running' THEN 'worker_interrupted' ELSE 'worker_offline' END
        WHERE status IN ('queued','running') AND deadline<=?""", (stamp.isoformat(),))
    conn.execute("""DELETE FROM reach_out_pc_lookups
        WHERE status IN ('failed','done') AND deadline<=?""", ((stamp - RECEIPT_LIFETIME).isoformat(),))


def failure(code):
    if code == EXHAUSTED:
        return packs.lookup_error(prospeo_contacts.ProspeoError(code))
    if code == 'no_verified_email':
        return jsonify(error='No verified email was found. No reveal credit was used.'), 404
    if code in {'worker_offline', 'worker_interrupted'}:
        return jsonify(error='The contact worker did not finish. No Reach Out credit was used.'), 503
    return jsonify(error='Contact lookup is temporarily unavailable.'), 503


def request_lookup(conn, user_id, company_id, candidate_id):
    """Called after the authenticated user's entitlement checks, in their write transaction."""
    stamp = utc_now()
    expire(conn, stamp)
    lookup_id = request.form.get('lookup_id')
    if lookup_id is not None:
        if not TOKEN.fullmatch(lookup_id):
            return jsonify(error='Invalid contact lookup.'), 400
        existing = conn.execute("""SELECT id,status,error_code FROM reach_out_pc_lookups
            WHERE id=? AND company_id=? AND candidate_id IS ?""",
            (lookup_id, company_id, candidate_id)).fetchone()
        if existing is None or existing['status'] == 'done':
            return jsonify(error='The lookup changed. Reload the page and try again.'), 409
        if existing['status'] == 'failed':
            return failure(existing['error_code'])
        return jsonify(lookup_id=existing['id']), 202
    existing = conn.execute("""SELECT id FROM reach_out_pc_lookups
        WHERE company_id=? AND candidate_id IS ? AND status IN ('queued','running')""",
        (company_id, candidate_id)).fetchone()
    if existing:
        return jsonify(lookup_id=existing['id']), 202
    if not packs.provider_budget(conn):
        return failure(EXHAUSTED)
    if conn.execute("""SELECT 1 FROM reach_out_pc_lookups
            WHERE user_id=? AND status IN ('queued','running')""", (user_id,)).fetchone():
        return jsonify(error='You already have a Reach Out lookup in progress.'), 409
    if conn.execute("SELECT COUNT(*) FROM reach_out_pc_lookups WHERE status='queued'").fetchone()[0] >= MAX_QUEUED:
        return jsonify(error='The contact worker is busy. Try again shortly.'), 503
    lookup_id = uuid.uuid4().hex
    conn.execute("""INSERT INTO reach_out_pc_lookups
        (id,user_id,company_id,candidate_id,status,created_at,deadline) VALUES (?,?,?,?,'queued',?,?)""",
        (lookup_id, user_id, company_id, candidate_id, stamp.isoformat(), (stamp + QUEUE_LIFETIME).isoformat()))
    return jsonify(lookup_id=lookup_id), 202


def claim(conn):
    stamp = utc_now()
    expire(conn, stamp)
    if conn.execute("SELECT 1 FROM reach_out_pc_lookups WHERE status='running'").fetchone():
        return None
    conn.execute("""UPDATE reach_out_pc_lookups SET status='failed',error_code='lookup_changed'
        WHERE status='queued' AND NOT EXISTS (
            SELECT 1 FROM accounts a JOIN users u ON u.id=a.user_id
            WHERE a.user_id=reach_out_pc_lookups.user_id AND a.email_verified=1 AND u.active=1)""")
    budget = conn.execute('SELECT remaining,pc_checked FROM reach_out_provider_budget WHERE id=1').fetchone()
    if not budget['remaining']:
        conn.execute("UPDATE reach_out_pc_lookups SET status='failed',error_code=? WHERE status='queued'", (EXHAUSTED,))
        return None
    entry = conn.execute("""SELECT q.id,c.name,p.provider_person_id FROM reach_out_pc_lookups q
        JOIN companies c ON c.id=q.company_id
        LEFT JOIN reach_out_person_candidates p ON p.id=q.candidate_id
        WHERE q.status='queued' ORDER BY q.created_at,q.id LIMIT 1""").fetchone()
    if entry is None:
        return None
    token = uuid.uuid4().hex
    check_budget = not budget['pc_checked']
    # A lost claim or response keeps the reservation. An expired call is never re-claimed.
    conn.execute('UPDATE reach_out_provider_budget SET remaining=remaining-1 WHERE id=1')
    conn.execute("""UPDATE reach_out_pc_lookups SET status='running', deadline=?, claim_token=?,check_budget=?
        WHERE id=?""", ((stamp + CLAIM_LIFETIME).isoformat(), token, check_budget, entry['id']))
    return dict(lookup_id=entry['id'], claim_token=token, company=entry['name'],
                person_id=entry['provider_person_id'], check_budget=check_budget)


def save_result(conn, job, data, stamp):
    if job['candidate_id'] is None:
        candidates = packs.search_people(data, dict(id=job['company_id'], name=job['company_name']))
        packs.save_search(conn, job['company_id'], candidates, stamp)
        return None, None
    candidate = conn.execute("""SELECT *, ? AS company_name FROM reach_out_person_candidates
        WHERE id=? AND company_id=?""", (job['company_name'], job['candidate_id'], job['company_id'])).fetchone()
    if candidate is None:
        return None, 'lookup_changed'
    contact_id = packs.save_reveal(conn, candidate, data, stamp)
    return contact_id, 'no_verified_email' if contact_id is None else None


def charge_owner(conn, job, contact_id, stamp):
    user_id = job['user_id']
    if not conn.execute("""SELECT 1 FROM accounts a JOIN users u ON u.id=a.user_id
            WHERE a.user_id=? AND a.email_verified=1 AND u.active=1""", (user_id,)).fetchone():
        return
    reveals, searches = packs.balances(conn, user_id, stamp)
    if job['candidate_id'] is None:
        if searches:
            conn.execute('INSERT OR IGNORE INTO reach_out_search_use VALUES (?,?)', (user_id, job['company_id']))
        return
    if not conn.execute('SELECT 1 FROM reach_out_search_use WHERE user_id=? AND company_id=?',
                        (user_id, job['company_id'])).fetchone():
        return
    if reveals or packs.email_already_revealed(conn, user_id, contact_id):
        packs.record_reveal(conn, user_id, job['candidate_id'], contact_id)


def settle_budget(conn, job, value):
    error = value['error_code']
    if error == EXHAUSTED:
        conn.execute('UPDATE reach_out_provider_budget SET remaining=0 WHERE id=1')
        return
    data = value['result']
    no_charge = (not value['called'] or error in packs.UNCHARGED_ERRORS or
                 error is None and (data is None or job['candidate_id'] is None and data.get('results') == []))
    remaining = packs.provider_budget(conn) + int(no_charge)
    available = value['available']
    if available is not None:
        remaining = min(remaining, max(0, available - int(not no_charge)))
    conn.execute("""UPDATE reach_out_provider_budget SET remaining=?,
        pc_checked=CASE WHEN ? IS NULL THEN pc_checked ELSE 1 END WHERE id=1""", (remaining, available))


def register_worker(routes, connection):
    from backend.cloud_worker import body

    @routes.post('/contacts/pack-result')
    def save_pack_lookup():
        value = body()
        if set(value) != {'lookup_id', 'claim_token', 'available', 'called', 'result', 'error_code'}:
            raise ValueError('Invalid Reach Out result fields')
        if not all(isinstance(value[k], str) and TOKEN.fullmatch(value[k]) for k in ('lookup_id', 'claim_token')):
            raise ValueError('Invalid Reach Out claim')
        available, data, error = value['available'], value['result'], value['error_code']
        if (available is not None and (type(available) is not int or not 0 <= available <= packs.MAX_PROVIDER_CREDITS)
                or type(value['called']) is not bool or data is not None and not isinstance(data, dict)
                or error is not None and (not isinstance(error, str) or error not in PROVIDER_ERRORS)
                or error is not None and data is not None or not value['called'] and error is None):
            raise ValueError('Invalid Reach Out result')
        conn, stamp = connection(), utc_now()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            expire(conn, stamp)
            job = conn.execute("""SELECT q.*,c.name AS company_name FROM reach_out_pc_lookups q
                JOIN companies c ON c.id=q.company_id WHERE q.id=? AND q.claim_token=?""",
                (value['lookup_id'], value['claim_token'])).fetchone()
            if job is None or job['status'] == 'queued' or job['error_code'] == 'worker_interrupted':
                return {'error': 'Reach Out task ownership changed or expired'}, 409
            if job['status'] in ('done', 'failed'):
                return {'saved': True, 'duplicate': True}
            if (available is not None and not job['check_budget']
                    or job['check_budget'] and value['called'] and not available):
                raise ValueError('Invalid Reach Out budget check')
            settle_budget(conn, job, value)
            contact_id = None
            if error is None:
                try:
                    contact_id, error = save_result(conn, job, data, stamp)
                except prospeo_contacts.ProspeoError as issue:
                    error = str(issue)
            if error is None:
                charge_owner(conn, job, contact_id, stamp)
            else:
                current_app.logger.warning('PC Reach Out lookup failed (operation=%s code=%s)',
                                           'reveal' if job['candidate_id'] else 'search', error)
            conn.execute('UPDATE reach_out_pc_lookups SET status=?,error_code=? WHERE id=?',
                         ('failed' if error else 'done', error, job['id']))
        return {'saved': True, 'duplicate': False}
