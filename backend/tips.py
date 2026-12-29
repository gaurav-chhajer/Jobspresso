"""One-time tips, independent of Reach Out entitlements."""

import os
import re
import sqlite3

import requests
from flask import current_app, g, redirect, render_template, request, url_for

from .reach_out_billing import provider_call, settings, valid_id


def captured_payment(result, tip):
    amount = tip['rupees'] * 100
    if (result.get('id') != tip['link_id'] or result.get('currency') != 'INR'
            or result.get('amount') != amount or result.get('amount_paid') != amount
            or result.get('status') != 'paid'):
        return None
    payments = result.get('payments')
    if not isinstance(payments, list):
        return None
    for payment in payments:
        if (isinstance(payment, dict) and payment.get('status') == 'captured'
                and payment.get('amount') == amount and valid_id(payment.get('payment_id'), 'pay')):
            return payment['payment_id']
    return None


def register_routes(app, connection, context, now, *, live):
    # Only the trusted hosting mode selects the SQL table and credential namespace.
    table = 'live_tips' if live else 'test_tips'
    @app.route('/support', methods=['GET', 'POST'])
    def support():
        if live:
            key = os.environ.get('LIVE_RAZORPAY_KEY_ID', '').strip()
            secret = os.environ.get('LIVE_RAZORPAY_KEY_SECRET', '').strip()
        else:
            key, secret, _ = settings()
        prefix = 'rzp_live_' if live else 'rzp_test_'
        enabled = bool(key.startswith(prefix) and secret)
        conn = connection()
        user_id = g.user['id']

        def page(status=200, **values):
            return render_template('support.html', **context(), enabled=enabled, live=live, **values), status

        if request.method == 'GET':
            link = request.args.get('tip')
            if not link:
                pending = conn.execute(f'''SELECT link_id, rupees FROM {table}
                    WHERE user_id=? AND payment_id IS NULL ORDER BY rowid DESC LIMIT 5''',
                                       (user_id,)).fetchall()
                return page(pending=pending)
            if not valid_id(link, 'plink'):
                return page(404, problem='Tip not found.')
            tip = conn.execute(f'SELECT * FROM {table} WHERE link_id=? AND user_id=?',
                               (link, user_id)).fetchone()
            if not tip:
                return page(404, problem='Tip not found.')
            return page(tip=tip)

        if not enabled:
            return page(503, problem='Checkout is unavailable.')
        link = request.form.get('link')
        tip = None
        try:
            if link is None:
                value = request.form.get('amount', '')
                if not re.fullmatch('[1-9][0-9]{1,4}', value) or not 50 <= int(value) <= 10000:
                    return page(400, problem='Choose a whole amount from ₹50 to ₹10,000.')
                amount = int(value)
                result = provider_call('POST', 'payment_links', key, secret, {
                    'amount': amount * 100, 'currency': 'INR', 'accept_partial': False,
                    'description': 'Jobspresso voluntary tip', 'reminder_enable': False,
                })
                link = result.get('id')
                checkout = result.get('short_url')
                if (not valid_id(link, 'plink') or not isinstance(checkout, str)
                        or not re.fullmatch(r'https://rzp\.io/[A-Za-z0-9_/-]+', checkout)
                        or result.get('amount') != amount * 100 or result.get('currency') != 'INR'
                        or result.get('status') != 'created'):
                    raise ValueError('Invalid checkout response')
                with conn:
                    conn.execute(f'INSERT INTO {table}(link_id,user_id,rupees) VALUES(?,?,?)',
                                 (link, user_id, amount))
                return page(checkout=checkout, tip=dict(link_id=link, rupees=amount))

            if not valid_id(link, 'plink'):
                return page(400, problem='Invalid tip reference.')
            tip = conn.execute(f'SELECT * FROM {table} WHERE link_id=? AND user_id=?',
                               (link, user_id)).fetchone()
            if not tip:
                return page(404, problem='Tip not found.')
            if not tip['payment_id']:
                result = provider_call('GET', 'payment_links/' + link, key, secret)
                payment = captured_payment(result, tip)
                if not payment:
                    return page(tip=tip, problem='Payment not confirmed yet. Check again before paying again.')
                with conn:
                    conn.execute(f'''UPDATE {table} SET payment_id=?, verified_at=?
                                    WHERE link_id=? AND user_id=? AND payment_id IS NULL''',
                                 (payment, now().isoformat(), link, user_id))
            return redirect(url_for('support', tip=link), 303)
        except (requests.RequestException, ValueError, sqlite3.IntegrityError) as error:
            current_app.logger.warning('Tip checkout failed (%s)', type(error).__name__)
            return page(502, problem='Could not confirm checkout. Check your payment before trying again.',
                        tip=tip)

    @app.get('/admin/tips')
    def tip_history():
        if not g.account['is_admin']:
            return 'Administrator access required.', 403
        conn = connection()
        totals = conn.execute(f'''SELECT count(*) AS entries, coalesce(sum(rupees),0) AS total
                                 FROM {table} WHERE verified_at IS NOT NULL''').fetchone()
        rows = conn.execute(f'''SELECT verified_at, rupees, payment_id FROM {table}
                               WHERE verified_at IS NOT NULL ORDER BY verified_at DESC LIMIT 50''').fetchall()
        return render_template('support.html', **context(), totals=totals, history=rows, live=live)
