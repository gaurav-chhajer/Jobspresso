"""Razorpay subscription checkout and durable Reach Out billing periods."""

import json
import os
import re
import secrets
from urllib.parse import urlsplit
from datetime import timezone

import razorpay
import requests
from flask import current_app, g, jsonify, redirect, render_template, request, url_for
from razorpay.errors import SignatureVerificationError

from backend.cloudflare_proxy import ORIGIN as CLOUDFLARE_ORIGIN


TIERS = {50: 20000, 100: 30000}
WEBHOOK_MAX_BYTES = 65536
TERMINAL_EVENTS = {'subscription.cancelled', 'subscription.completed', 'subscription.expired'}
TERMINAL_STATUSES = {'cancelled', 'completed', 'expired'}


def period(conn, user_id, stamp):
    timestamp = int(stamp.timestamp())
    paid = conn.execute('''SELECT p.subscription_id, p.starts, s.allowance
        FROM reach_out_paid_periods p JOIN reach_out_subscriptions s ON s.id=p.subscription_id
        WHERE s.user_id=? AND p.starts<=? AND p.ends>?
        ORDER BY p.starts DESC LIMIT 1''', (user_id, timestamp, timestamp)).fetchone()
    if paid:
        return f"{paid['subscription_id']}:{paid['starts']}", paid['allowance']
    return stamp.astimezone(timezone.utc).strftime('%Y-%m'), 5


def settings():
    return tuple(os.environ.get(name, '').strip() for name in (
        'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET',
    ))


def valid_id(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r'_[A-Za-z0-9]{1,40}', value) is not None


def valid_signature(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def automatic_checkout_available(key, secret, webhook_secret, is_admin):
    return bool(secret and webhook_secret and (
        key.startswith('rzp_live_') or (is_admin and key.startswith('rzp_test_'))
    ))


def fulfill_pack(conn, payload, stamp):
    link = payload['payment_link']['entity']
    payment = payload['payment']['entity']
    link_id, payment_id = link['id'], payment['id']
    if not valid_id(link_id, 'plink') or not valid_id(payment_id, 'pay'):
        raise ValueError('Invalid payment link or payment ID')
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        order = conn.execute('SELECT * FROM reach_out_pack_checkouts WHERE link_id=?', (link_id,)).fetchone()
        if order is None:
            return
        if (link['reference_id'] != order['reference_id'] or link['status'] != 'paid'
                or link['currency'] != 'INR' or link['amount'] != order['amount']
                or link['amount_paid'] != order['amount'] or payment['status'] != 'captured'
                or payment['currency'] != 'INR' or payment['amount'] != order['amount']):
            raise ValueError('Invalid pack payment')
        if order['payment_id'] == payment_id:
            return
        if order['payment_id'] or conn.execute('SELECT 1 FROM reach_out_paid_periods WHERE payment_id=?',
                                               (payment_id,)).fetchone():
            raise ValueError('Payment already recorded')
        grant = conn.execute('''INSERT INTO reach_out_pack_grants (payment_id,user_id,tier,granted_at)
            VALUES (?,?,?,?) ON CONFLICT(payment_id) DO NOTHING''',
            (payment_id, order['user_id'], order['tier'], stamp.isoformat()))
        if grant.rowcount != 1:
            existing = conn.execute('SELECT user_id,tier FROM reach_out_pack_grants WHERE payment_id=?',
                                    (payment_id,)).fetchone()
            if existing['user_id'] != order['user_id'] or existing['tier'] != order['tier'] or conn.execute(
                'SELECT 1 FROM reach_out_pack_checkouts WHERE payment_id=?', (payment_id,)
            ).fetchone():
                raise ValueError('Payment already recorded')
        conn.execute('UPDATE reach_out_pack_checkouts SET payment_id=? WHERE link_id=?', (payment_id, link_id))


def provider_call(method, path, key, secret, payload=None):
    response = requests.request(method, f'https://api.razorpay.com/v1/{path}',
                                auth=(key, secret), json=payload, timeout=(3, 6),
                                allow_redirects=False)
    response.raise_for_status()
    result = response.json()
    if response.status_code not in (200, 201) or not isinstance(result, dict):
        raise ValueError('Unexpected Razorpay response')
    return result


def provider_error(error):
    status = error.response.status_code if isinstance(error, requests.HTTPError) else None
    current_app.logger.warning('Reach Out billing request failed (%s, status=%s)',
                               type(error).__name__, status)
    if status == 401:
        return jsonify(error='Razorpay authentication failed.'), 401
    return jsonify(error='Razorpay is temporarily unavailable. Try again shortly.'), 500


def register_routes(app, connection, context, now):
    def payment_link(tier):
        value = os.environ.get(f'RAZORPAY_REACH_OUT_{tier}_PAYMENT_LINK', '').strip()
        try:
            parsed = urlsplit(value)
        except ValueError:
            current_app.logger.warning('Invalid Razorpay Payment Link configuration (tier=%s)', tier)
            return ''
        if parsed.scheme == 'https' and parsed.netloc == 'pages.razorpay.com' and parsed.path not in ('', '/'):
            return value
        return ''

    @app.get('/reach-out/plans')
    def reach_out_plans():
        from backend import reach_out_packs
        if 'razorpay_payment_link_id' in request.args:
            return redirect(url_for('reach_out_plans'))
        conn = connection()
        user_id = g.user['id']
        reveals, searches = reach_out_packs.balances(conn, user_id, now())
        subscription = conn.execute('SELECT * FROM reach_out_subscriptions WHERE user_id=? AND closed=0',
                                    (user_id,)).fetchone()
        key, secret, webhook_secret = settings()
        return render_template('reach_out_plans.html', **context(), reveals=reveals, searches=searches,
                               subscription=subscription, cancellation_available=bool(key and secret),
                               automatic_checkout=automatic_checkout_available(
                                   key, secret, webhook_secret, g.account['is_admin']),
                               test_checkout=key.startswith('rzp_test_'),
                               payment_links={tier: payment_link(tier) for tier in reach_out_packs.PACKS},
                               packs=reach_out_packs.PACKS,
                               waitlisted=conn.execute('SELECT 1 FROM reach_out_waitlist WHERE user_id=?',
                                                       (user_id,)).fetchone() is not None,
                               budget_exhausted=not reach_out_packs.provider_budget(conn))

    @app.post('/reach-out/checkout')
    def reach_out_checkout():
        from backend import reach_out_packs
        tier = request.form.get('tier', '')
        if tier not in {'50', '100'}:
            return jsonify(error='Choose a valid Reach Out pack.'), 400
        key, secret, webhook_secret = settings()
        if not automatic_checkout_available(key, secret, webhook_secret, g.account['is_admin']):
            return jsonify(error='Automatic checkout is unavailable.'), 503
        conn = connection()
        if not reach_out_packs.provider_budget(conn):
            return jsonify(error='Reach Out is out of provider credits.'), 409
        tier = int(tier)
        amount = TIERS[tier]
        reference = secrets.token_hex(16)
        try:
            link = provider_call('POST', 'payment_links', key, secret, {
                'amount': amount, 'currency': 'INR', 'accept_partial': False,
                'reference_id': reference, 'description': f'Jobspresso Reach Out: {tier} email reveals',
                'callback_url': CLOUDFLARE_ORIGIN + url_for('reach_out_plans'),
                'callback_method': 'get',
            })
            link_id, checkout_url = link.get('id'), link.get('short_url')
            if not valid_id(link_id, 'plink') or not isinstance(checkout_url, str):
                raise ValueError('Invalid Razorpay payment link')
            parsed = urlsplit(checkout_url)
            if (parsed.scheme != 'https' or parsed.netloc != 'rzp.io' or not parsed.path.strip('/')
                    or link.get('reference_id') != reference):
                raise ValueError('Invalid Razorpay checkout URL or reference')
        except (requests.RequestException, ValueError) as error:
            return provider_error(error)
        with conn:
            conn.execute('''INSERT INTO reach_out_pack_checkouts (link_id,reference_id,user_id,tier,amount)
                VALUES (?,?,?,?,?)''', (link_id, reference, g.user['id'], tier, amount))
        return render_template('reach_out_checkout.html', **context(), checkout_url=checkout_url)

    @app.post('/api/create-subscription')
    def reach_out_create_subscription():
        return jsonify(error='New Reach Out subscriptions are closed. Choose a one-time pack.'), 410

    @app.post('/api/verify-payment')
    def reach_out_verify_payment():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error='Missing payment details.'), 400
        subscription_id = data.get('razorpay_subscription_id')
        payment_id = data.get('razorpay_payment_id')
        signature = data.get('razorpay_signature')
        if not valid_id(subscription_id, 'sub') or not valid_id(payment_id, 'pay') or not valid_signature(signature):
            return jsonify(error='Invalid payment details.'), 400
        key, secret, *_ = settings()
        if not key or not secret:
            return jsonify(error='Reach Out billing is unavailable.'), 503
        conn = connection()
        row = conn.execute('SELECT id FROM reach_out_subscriptions WHERE id=? AND user_id=?',
                           (subscription_id, g.user['id'])).fetchone()
        if row is None:
            return jsonify(error='Subscription could not be verified.'), 400
        try:
            razorpay.Client(auth=(key, secret)).utility.verify_subscription_payment_signature({
                'razorpay_subscription_id': row['id'], 'razorpay_payment_id': payment_id,
                'razorpay_signature': signature,
            })
        except SignatureVerificationError:
            return jsonify(error='Payment signature does not match.'), 400
        with conn:
            conn.execute('UPDATE reach_out_subscriptions SET authorized=1 WHERE id=?', (row['id'],))
        return jsonify(success=True)

    @app.post('/api/cancel-subscription')
    def reach_out_cancel_subscription():
        key, secret, *_ = settings()
        if not key or not secret:
            return jsonify(error='Reach Out billing is unavailable.'), 503
        conn = connection()
        row = conn.execute('SELECT * FROM reach_out_subscriptions WHERE user_id=? AND closed=0',
                           (g.user['id'],)).fetchone()
        if row is None:
            return jsonify(error='No subscription to cancel.'), 404
        if row['cancel_requested']:
            return jsonify(success=True)
        try:
            path = f"subscriptions/{row['id']}"
            remote = provider_call('GET', path, key, secret)
            status = remote.get('status')
            if status not in TERMINAL_STATUSES:
                if status not in {'created', 'authenticated', 'active', 'pending', 'halted', 'paused'}:
                    raise ValueError('Unknown Razorpay subscription status')
                remote = provider_call('POST', f'{path}/cancel', key, secret,
                                       {'cancel_at_cycle_end': status != 'created'})
        except (requests.RequestException, ValueError) as error:
            return provider_error(error)
        with conn:
            if remote.get('status') in TERMINAL_STATUSES:
                conn.execute('UPDATE reach_out_subscriptions SET closed=1 WHERE id=?', (row['id'],))
            else:
                conn.execute('UPDATE reach_out_subscriptions SET cancel_requested=1 WHERE id=?', (row['id'],))
        return jsonify(success=True)

    @app.post('/api/razorpay/webhook')
    def reach_out_webhook():
        _, _, secret, *_ = settings()
        if not secret:
            return jsonify(error='Webhook unavailable.'), 503
        signature = request.headers.get('X-Razorpay-Signature')
        if not valid_signature(signature):
            return jsonify(error='Invalid webhook signature.'), 400
        raw = request.stream.read(WEBHOOK_MAX_BYTES + 1)
        if len(raw) > WEBHOOK_MAX_BYTES:
            return jsonify(error='Webhook too large.'), 413
        try:
            body = raw.decode('utf-8')
            razorpay.Client().utility.verify_webhook_signature(body, signature, secret)
            event = json.loads(body)
            kind = event['event']
            if kind == 'payment_link.paid':
                fulfill_pack(connection(), event['payload'], now())
                return jsonify(success=True)
            if kind not in TERMINAL_EVENTS and kind != 'subscription.charged':
                return jsonify(success=True)
            subscription = event['payload']['subscription']['entity']
            subscription_id = subscription['id']
            if not valid_id(subscription_id, 'sub'):
                raise ValueError('Invalid subscription ID')
        except (SignatureVerificationError, KeyError, TypeError, ValueError):
            return jsonify(error='Invalid webhook.'), 400
        conn = connection()
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM reach_out_subscriptions WHERE id=?', (subscription_id,)).fetchone()
            if row is None:
                return jsonify(success=True)
            if kind in TERMINAL_EVENTS:
                conn.execute('UPDATE reach_out_subscriptions SET closed=1 WHERE id=?', (subscription_id,))
                return jsonify(success=True)
            try:
                payment = event['payload']['payment']['entity']
                start, end = subscription['current_start'], subscription['current_end']
                if (subscription['plan_id'] != row['plan_id'] or not valid_id(payment['id'], 'pay')
                        or payment['status'] != 'captured' or payment['amount'] != TIERS[row['allowance']]
                        or payment['currency'] != 'INR' or type(start) is not int or type(end) is not int
                        or not 0 < start < end <= 253402300799):
                    raise ValueError('Invalid charge')
            except (KeyError, TypeError, ValueError):
                return jsonify(error='Invalid subscription charge.'), 400
            if conn.execute('SELECT 1 FROM reach_out_pack_grants WHERE payment_id=?', (payment['id'],)).fetchone():
                return jsonify(error='Payment already recorded for a pack.'), 409
            conn.execute('''INSERT INTO reach_out_paid_periods (subscription_id,starts,ends,payment_id)
                VALUES (?,?,?,?) ON CONFLICT DO NOTHING''', (subscription_id, start, end, payment['id']))
            conn.execute('UPDATE reach_out_subscriptions SET authorized=1 WHERE id=?', (subscription_id,))
        return jsonify(success=True)
