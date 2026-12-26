"""One-time Reach Out packs and capped Prospeo lookups."""

import os
import re

import requests
from flask import current_app, flash, g, jsonify, redirect, request, url_for

from backend import prospeo_contacts, reach_out_billing
from backend.contact_discovery import hiring_role, usable_person_address


PACKS = {50: (200, 10), 100: (300, 20)}
FREE_REVEALS = 5
FREE_SEARCHES = 1
MAX_ADMIN_TOPUP = 100
MAX_PROVIDER_CREDITS = 100
WAITLIST_MESSAGE = 'Reach Out has reached its provider budget. Join the waitlist for more searches.'
UNCHARGED_ERRORS = frozenset({
    'prospeo_rate_limit', 'prospeo_authentication', 'prospeo_plan_required',
    'prospeo_invalid_request', 'prospeo_invalid_datapoints',
})


def balances(conn, user_id, stamp):
    granted = conn.execute('SELECT COALESCE(SUM(tier),0) FROM reach_out_pack_grants WHERE user_id=?',
                           (user_id,)).fetchone()[0]
    legacy_allowance = conn.execute('''SELECT COALESCE(SUM(s.allowance),0)
        FROM reach_out_paid_periods p JOIN reach_out_subscriptions s ON s.id=p.subscription_id
        WHERE s.user_id=? AND p.starts<=?''', (user_id, int(stamp.timestamp()))).fetchone()[0]
    reveals = conn.execute('SELECT COALESCE(SUM(charged),0) FROM reach_out_reveals WHERE user_id=?',
                           (user_id,)).fetchone()[0]
    searches = conn.execute('SELECT COUNT(*) FROM reach_out_search_use WHERE user_id=?', (user_id,)).fetchone()[0]
    extra_reveals, extra_searches = conn.execute('''SELECT COALESCE(SUM(reveals),0), COALESCE(SUM(searches),0)
        FROM reach_out_admin_topups WHERE user_id=?''', (user_id,)).fetchone()
    return (
        max(0, FREE_REVEALS + granted + legacy_allowance + extra_reveals - reveals),
        max(0, FREE_SEARCHES + granted // 5 + legacy_allowance + extra_searches - searches),
    )


def provider_budget(conn):
    return conn.execute('SELECT remaining FROM reach_out_provider_budget WHERE id=1').fetchone()[0]


def provider_lookup(conn, endpoint, payload):
    key = os.environ.get('PROSPEO_API_KEY', '').strip()
    if not key:
        raise prospeo_contacts.ProspeoError('prospeo_not_configured')
    remaining = provider_budget(conn)
    if remaining == MAX_PROVIDER_CREDITS:
        account = prospeo_contacts.request_data('account-information', key).get('response')
        available = account.get('remaining_credits') if isinstance(account, dict) else None
        if type(available) is not int or available < 0:
            raise prospeo_contacts.ProspeoError('prospeo_invalid_response')
        remaining = min(remaining, available)
        conn.execute('UPDATE reach_out_provider_budget SET remaining=? WHERE id=1', (remaining,))
    if not remaining:
        raise prospeo_contacts.ProspeoError('prospeo_credits_exhausted')
    # Reserve before making the request. Keep the reservation on ambiguous failures.
    conn.execute('UPDATE reach_out_provider_budget SET remaining=remaining-1 WHERE id=1')
    try:
        result = prospeo_contacts.request_data(endpoint, key, payload)
    except prospeo_contacts.ProspeoError as error:
        code = str(error)
        if code == 'prospeo_credits_exhausted':
            conn.execute('UPDATE reach_out_provider_budget SET remaining=0 WHERE id=1')
        elif code in UNCHARGED_ERRORS:
            conn.execute('UPDATE reach_out_provider_budget SET remaining=remaining+1 WHERE id=1')
        raise
    if result is None:
        conn.execute('UPDATE reach_out_provider_budget SET remaining=remaining+1 WHERE id=1')
    return result


def lookup_error(error):
    if isinstance(error, prospeo_contacts.ProspeoError) and str(error) == 'prospeo_credits_exhausted':
        return jsonify(error=WAITLIST_MESSAGE, waitlist_url=url_for('reach_out_plans')), 429
    current_app.logger.warning('Reach Out provider request failed (%s)', type(error).__name__)
    return jsonify(error='Contact lookup is temporarily unavailable.'), 503


def company_for_job(conn, job_id):
    return conn.execute('''SELECT companies.id, companies.name FROM jobs
        JOIN companies ON companies.id=jobs.company_id WHERE jobs.id=?''', (job_id,)).fetchone()


def email_already_revealed(conn, user_id, contact_id):
    return conn.execute('''SELECT 1 FROM reach_out_reveals r
        JOIN reach_out_person_candidates c ON c.id=r.candidate_id
        JOIN company_contacts previous ON previous.id=c.contact_id
        JOIN company_contacts selected ON selected.id=? AND selected.email=previous.email
        WHERE r.user_id=? LIMIT 1''', (contact_id, user_id)).fetchone() is not None


def search_payload(company_name):
    return {'page': 1, 'filters': {
        'company': {'names': {'include': [company_name]}},
        'person_job_title': {'include': prospeo_contacts.SEARCH_TITLES, 'match_mode': 'CONTAINS'},
        'person_contact_details': {'email': ['VERIFIED']},
    }}


def reveal_payload(person_id):
    return {'only_verified_email': True, 'enrich_mobile': False, 'data': {'person_id': person_id}}


def search_people(result, company):
    records = [] if result is None else result.get('results')
    if not isinstance(records, list) or len(records) > 25:
        raise prospeo_contacts.ProspeoError('prospeo_invalid_response')
    candidates = {}
    employers = set()
    for record in records:
        pair = prospeo_contacts.identity(record, company['name'], hiring_role)
        if pair:
            person, employer = pair
            employers.add(employer['company_id'])
            candidates[person['person_id']] = (company['id'], person['person_id'],
                                                person['full_name'], person['current_job_title'])
    if len(employers) > 1:
        raise prospeo_contacts.ProspeoError('prospeo_company_ambiguous')
    return candidates.values()


def save_search(conn, company_id, candidates, stamp):
    conn.execute('INSERT INTO reach_out_person_searches VALUES (?,?)', (company_id, stamp.isoformat()))
    conn.executemany('''INSERT INTO reach_out_person_candidates
        (company_id,provider_person_id,name,role) VALUES (?,?,?,?)''', candidates)


def save_reveal(conn, candidate, data, stamp):
    person = data.get('person') if isinstance(data, dict) else None
    if not isinstance(person, dict) or person.get('person_id') != candidate['provider_person_id']:
        return None
    contact = prospeo_contacts.confirmed_contact(data, candidate['company_name'], hiring_role, usable_person_address)
    if not contact or contact['name'].casefold() != candidate['name'].strip().casefold():
        return None
    contact_id = conn.execute('''INSERT INTO company_contacts
        (company_id,name,role,email,source_url,evidence,found_at) VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(company_id,email) DO UPDATE SET name=excluded.name, role=excluded.role,
            source_url=excluded.source_url, evidence=excluded.evidence, found_at=excluded.found_at
        RETURNING id''', (candidate['company_id'], contact['name'], contact['role'], contact['email'],
                          contact['source_url'], contact['evidence'], stamp.isoformat())).fetchone()[0]
    conn.execute('UPDATE reach_out_person_candidates SET contact_id=? WHERE id=?',
                 (contact_id, candidate['id']))
    return contact_id


def record_reveal(conn, user_id, candidate_id, contact_id):
    known = email_already_revealed(conn, user_id, contact_id)
    conn.execute('INSERT INTO reach_out_reveals VALUES (?,?,?) ON CONFLICT DO NOTHING',
                 (user_id, candidate_id, int(not known)))


def register_routes(app, connection, now, *, use_pc):
    from backend import reach_out_pc

    @app.post('/jobs/<int:job_id>/reach-out/search')
    def reach_out_search(job_id):
        if not 0 < job_id <= 2147483647:
            return jsonify(error='Job not found.'), 404
        conn = connection()
        user_id = g.user['id']
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            company = company_for_job(conn, job_id)
            if company is None:
                return jsonify(error='Job not found.'), 404
            if conn.execute('SELECT 1 FROM reach_out_search_use WHERE user_id=? AND company_id=?',
                            (user_id, company['id'])).fetchone():
                return jsonify(success=True)
            if not balances(conn, user_id, now())[1]:
                return jsonify(error='You have used all your company searches.', plans_url=url_for('reach_out_plans')), 429
            if not conn.execute('SELECT 1 FROM reach_out_person_searches WHERE company_id=?',
                                (company['id'],)).fetchone():
                if use_pc:
                    return reach_out_pc.request_lookup(conn, user_id, company['id'], None)
                try:
                    result = provider_lookup(conn, 'search-person', search_payload(company['name']))
                    candidates = search_people(result, company)
                except (prospeo_contacts.ProspeoError, requests.RequestException) as error:
                    return lookup_error(error)
                if result is not None and not result['results']:
                    conn.execute('UPDATE reach_out_provider_budget SET remaining=remaining+1 WHERE id=1')
                save_search(conn, company['id'], candidates, now())
            conn.execute('INSERT INTO reach_out_search_use VALUES (?,?)', (user_id, company['id']))
        return jsonify(success=True)

    @app.post('/jobs/<int:job_id>/reach-out/reveal/<int:candidate_id>')
    def reach_out_reveal(job_id, candidate_id):
        conn = connection()
        user_id = g.user['id']
        if not 0 < candidate_id <= 2147483647 or not 0 < job_id <= 2147483647:
            return jsonify(error='Contact not found.'), 404
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            candidate = conn.execute('''SELECT c.*, companies.name company_name FROM reach_out_person_candidates c
                JOIN jobs ON jobs.company_id=c.company_id
                JOIN companies ON companies.id=c.company_id
                JOIN reach_out_search_use s ON s.company_id=c.company_id
                WHERE jobs.id=? AND c.id=? AND s.user_id=?''', (job_id, candidate_id, user_id)).fetchone()
            if candidate is None:
                return jsonify(error='Contact not found.'), 404
            revealed = conn.execute('SELECT 1 FROM reach_out_reveals WHERE user_id=? AND candidate_id=?',
                                    (user_id, candidate_id)).fetchone()
            if revealed and candidate['contact_id'] is not None:
                return jsonify(success=True)
            contact_id = candidate['contact_id']
            already_known = revealed or email_already_revealed(conn, user_id, contact_id)
            if not already_known and not balances(conn, user_id, now())[0]:
                return jsonify(error='You are out of email reveal credits.', plans_url=url_for('reach_out_plans')), 429
            if contact_id is None:
                if use_pc:
                    return reach_out_pc.request_lookup(conn, user_id, candidate['company_id'], candidate_id)
                try:
                    data = provider_lookup(conn, 'enrich-person', reveal_payload(candidate['provider_person_id']))
                except (prospeo_contacts.ProspeoError, requests.RequestException) as error:
                    return lookup_error(error)
                contact_id = save_reveal(conn, candidate, data, now())
                if contact_id is None:
                    return jsonify(error='No verified email was found. No reveal credit was used.'), 404
            record_reveal(conn, user_id, candidate_id, contact_id)
        return jsonify(success=True)

    @app.post('/reach-out/waitlist')
    def reach_out_join_waitlist():
        conn = connection()
        with conn:
            conn.execute('INSERT INTO reach_out_waitlist VALUES (?,?) ON CONFLICT DO NOTHING',
                         (g.user['id'], now().isoformat()))
        flash('You are on the Reach Out waitlist.')
        return redirect(url_for('reach_out_plans'))

    @app.post('/admin/reach-out/top-up')
    def reach_out_admin_topup():
        if not g.account['is_admin']:
            return 'Administrator access required.', 403
        request_id = request.form.get('request_id', '')
        reveals = request.form.get('reveals', '')
        searches = request.form.get('searches', '')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', request_id) or any(
            not re.fullmatch(r'[0-9]{1,3}', value) for value in (reveals, searches)
        ):
            return 'Enter valid Reach Out credit amounts.', 400
        reveals, searches = int(reveals), int(searches)
        if max(reveals, searches) > MAX_ADMIN_TOPUP or not (reveals or searches):
            return f'Add between 1 and {MAX_ADMIN_TOPUP} credits for at least one credit type.', 400
        user_id = g.user['id']
        stamp = now()
        conn = connection()
        with conn:
            topup = conn.execute('''INSERT INTO reach_out_admin_topups
                (user_id, request_id, reveals, searches, granted_at) VALUES (?,?,?,?,?)
                ON CONFLICT(user_id, request_id) DO NOTHING''',
                (user_id, request_id, reveals, searches, stamp.isoformat()))
            if topup.rowcount != 1:
                return 'This top-up has already been recorded.', 409
            from backend.admin import audit
            audit(conn, user_id, 'reach_out_admin_topup', 'user', user_id, stamp,
                  f'{reveals} email reveals, {searches} company searches')
        flash('Reach Out credits added to your account.')
        return redirect(url_for('admin.page', page='overview'))

    @app.post('/admin/reach-out/grant')
    def reach_out_grant_pack():
        if not g.account['is_admin']:
            return 'Administrator access required.', 403
        payment = request.form.get('payment_id', '').strip()
        account_id = request.form.get('account_id', '')
        tier = request.form.get('tier', '')
        if (not reach_out_billing.valid_id(payment, 'pay') or not re.fullmatch(r'[1-9][0-9]{0,9}', account_id)
                or tier not in {'50', '100'} or request.form.get('confirmed') != 'yes'):
            return 'Enter the account, pack, and verified Razorpay payment ID.', 400
        conn = connection()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('SELECT 1 FROM accounts WHERE user_id=?', (int(account_id),)).fetchone():
                return 'Account not found.', 404
            if conn.execute('SELECT 1 FROM reach_out_paid_periods WHERE payment_id=?', (payment,)).fetchone():
                return 'This payment has already been recorded for a subscription.', 409
            grant = conn.execute('''INSERT INTO reach_out_pack_grants VALUES (?,?,?,?)
                ON CONFLICT(payment_id) DO NOTHING''', (payment, int(account_id), int(tier), now().isoformat()))
            if grant.rowcount != 1:
                return 'This payment has already been recorded.', 409
            from backend.admin import audit
            audit(conn, g.user['id'], 'reach_out_pack_grant', 'user', int(account_id), now(), f'{tier} emails')
        flash('Reach Out pack granted.')
        return redirect(url_for('reach_out_plans'))
