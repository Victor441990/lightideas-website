"""LaptopSeal 2.0 admin dashboard (Phase 4): what Victor sees at /victor-admin/laptopseal-v2.

Everything here READS the new `lv2_` collections, except two deliberate actions that each need the administrator
password typed again: reversing a refunded payment, and clearing a customer's wrong-code lock. The old admin pages
and the old licence data are not touched.
"""
import csv
import datetime as dt
import io
import re

from flask import Response, jsonify, redirect, render_template, request, session, url_for

import laptopseal_v2 as v2
import laptopseal_v2_scheduler as sched

ACCOUNT_LIMIT = 500
RECENT_PAYMENTS = 25
EXPIRING_DAYS = 7
REVENUE_DAYS = 30
_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


def _naira(kobo):
    return int(kobo or 0) // 100


def _lagos_day(moment):
    return (moment + dt.timedelta(hours=1)).date()


def _iso(value):
    return v2.iso(value) if value else None


def _csv_cell(value):
    """A spreadsheet treats a cell starting with = + - @ as a formula. Never let customer text become one."""
    text = '' if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _paid(payment):
    return payment.get('status') == 'paid'


# ------------------------------------------------------------------ numbers
def revenue_by_day(db, now, days=REVENUE_DAYS):
    today = _lagos_day(now)
    buckets = {today - dt.timedelta(days=n): {'count': 0, 'kobo': 0} for n in range(days)}
    for payment in db.lv2_payments.find({}):
        if not _paid(payment):
            continue
        day = _lagos_day(payment['paid_at'])
        if day in buckets:
            buckets[day]['count'] += 1
            buckets[day]['kobo'] += payment.get('amount', 0)
    return [{'day': day.isoformat(), 'payments': b['count'], 'naira': _naira(b['kobo'])} for day, b in sorted(buckets.items())]


def _revenue_totals(db, now):
    totals = {'today': 0, 'week': 0, 'month': 0, 'all': 0}
    today = _lagos_day(now)
    for payment in db.lv2_payments.find({}):
        if not _paid(payment):
            continue
        amount, age = payment.get('amount', 0), (today - _lagos_day(payment['paid_at'])).days
        totals['all'] += amount
        totals['today'] += amount if age == 0 else 0
        totals['week'] += amount if 0 <= age < 7 else 0
        totals['month'] += amount if 0 <= age < 30 else 0
    return {key: _naira(value) for key, value in totals.items()}


def _account_row(db, account, now, renewals):
    payments = [p for p in db.lv2_payments.find({'account_id': account['_id']}) if _paid(p)]
    places = v2.places_summary(db, account['_id'], now)
    end = account.get('access_until')
    state = 'pending' if account.get('status') != 'active' else ('running' if end and end > now else 'ended')
    return {
        'id': account['_id'], 'name': account.get('name'), 'email': account.get('email'), 'phone': account.get('phone'),
        'status': account.get('status'), 'plan_state': state, 'plan_ends': _iso(end),
        'days_left': max(0, (end - now).days) if end and end > now else 0,
        'auto_renew': bool(account.get('auto_renew')), 'card_last4': (account.get('card') or {}).get('last4'),
        'laptops_used': places['places_used'], 'places_left': places['places_left'], 'places_total': places['places_total'],
        'payments': len(payments),
        'last_payment': _iso(max((p['paid_at'] for p in payments), default=None)),
        'created': _iso(account.get('created_at')), 'flags': v2.account_flags(db, account, now),
        'renewal': renewals.get(account['_id']), 'renewal_failed': bool(account.get('renewal_failed_at')),
    }


def overview(db, now, search='', plan_state=''):
    search = str(search or '').strip().lower()[:80]
    renewals = {}
    for doc in db.lv2_renewals.find({'state': {'$in': ['retrying', 'failed']}}).sort('cycle_end', 1):
        renewals[doc['account_id']] = {'state': doc['state'], 'tries': len(doc.get('attempts', [])), 'next_at': _iso(doc.get('next_at'))}
    accounts = list(db.lv2_accounts.find({}))
    rows = [_account_row(db, a, now, renewals) for a in sorted(accounts, key=lambda a: a.get('created_at') or now, reverse=True)]
    typed = re.sub(r'\D', '', search)
    typed = typed[1:] if typed.startswith('0') else typed          # 0803... and 234803... both find the stored 234803... number

    def matches(row):
        if not search:
            return True
        return (search in (row['email'] or '') or search in (row['name'] or '').lower()
                or (len(typed) >= 3 and typed in re.sub(r'\D', '', row['phone'] or '')))

    shown = [r for r in rows if matches(r) and (not plan_state or r['plan_state'] == plan_state)][:ACCOUNT_LIMIT]
    active = [r for r in rows if r['status'] == 'active']
    running = [r for r in active if r['plan_state'] == 'running']
    expiring = sorted([r for r in running if r['days_left'] <= EXPIRING_DAYS and r['plan_ends'] <= _iso(now + dt.timedelta(days=EXPIRING_DAYS))],
                      key=lambda r: r['plan_ends'])
    attention = [r for r in rows if r['renewal'] or r['renewal_failed'] or r['flags']]
    laptops_active = db.lv2_laptops.count_documents({'removed_at': None})
    recent = []
    for payment in db.lv2_payments.find({}).sort('paid_at', -1).limit(RECENT_PAYMENTS):
        owner = next((a for a in accounts if a['_id'] == payment['account_id']), {})
        recent.append({'reference': payment['reference'], 'email': owner.get('email'), 'name': owner.get('name'),
                       'naira': _naira(payment.get('amount')), 'channel': payment.get('channel'), 'paid_at': _iso(payment['paid_at']),
                       'period_end': _iso(payment['period_end']), 'source': payment.get('source'), 'status': payment.get('status')})
    usage_week = db.lv2_usage.count_documents({'at': {'$gte': now - dt.timedelta(days=7)}})
    return {
        'now': _iso(now), 'timer': sched.scheduler_status(db, now),
        'charging_on': None,           # filled in by the route (it knows the environment)
        'stats': {'accounts': len(rows), 'active': len(active), 'plans_running': len(running), 'plans_ended': len(active) - len(running),
                  'pending': len(rows) - len(active), 'expiring_soon': len(expiring), 'renewal_attention': len([r for r in rows if r['renewal'] or r['renewal_failed']]),
                  'flagged': len([r for r in rows if r['flags']]), 'laptops_used': sum(r['laptops_used'] for r in rows),
                  'laptops_active': laptops_active, 'usage_events_7d': usage_week, 'revenue': _revenue_totals(db, now),
                  'orphan_payments': db.lv2_audit.count_documents({'event': 'orphan_payment'})},
        'accounts': shown, 'shown': len(shown), 'expiring': expiring, 'attention': attention,
        'revenue_by_day': revenue_by_day(db, now), 'recent_payments': recent,
        'usage_by_check': usage_by_check(db, now),
    }


def usage_by_check(db, now, days=30):
    counts = {}
    for event in db.lv2_usage.find({'at': {'$gte': now - dt.timedelta(days=days)}}):
        counts[event['check']] = counts.get(event['check'], 0) + 1
    return [{'check': name, 'events': n} for name, n in sorted(counts.items(), key=lambda item: -item[1])]


def account_detail(db, account_id, now):
    account = db.lv2_accounts.find_one({'_id': str(account_id or '')})
    if not account:
        return None
    renewals = {}
    for doc in db.lv2_renewals.find({'account_id': account['_id'], 'state': {'$in': ['retrying', 'failed']}}):
        renewals[account['_id']] = {'state': doc['state'], 'tries': len(doc.get('attempts', [])), 'next_at': _iso(doc.get('next_at'))}
    row = _account_row(db, account, now, renewals)
    payments = [{'reference': p['reference'], 'naira': _naira(p.get('amount')), 'channel': p.get('channel'), 'paid_at': _iso(p['paid_at']),
                 'period_end': _iso(p['period_end']), 'source': p.get('source'), 'status': p.get('status'),
                 'reversal_reason': p.get('reversal_reason'), 'places': p.get('places', v2.MAX_LAPTOPS),
                 'places_used': p.get('places_used', 0), 'open': p.get('status') == 'paid' and p['period_end'] > now,
                 'laptops_tied': db.lv2_laptops.count_documents({'account_id': account['_id'], 'block': p['reference']})}
                for p in sorted(db.lv2_payments.find({'account_id': account['_id']}), key=lambda p: p['paid_at'], reverse=True)]
    laptops = []
    for laptop in sorted(db.lv2_laptops.find({'account_id': account['_id']}), key=lambda d: d['first_seen']):
        events = list(db.lv2_usage.find({'laptop_id': laptop['_id']}))
        laptops.append({'id': laptop['_id'], 'label': laptop.get('label') or 'Laptop', 'first_seen': _iso(laptop['first_seen']),
                        'last_seen': _iso(laptop['last_seen']), 'removed': bool(laptop.get('removed_at')), 'weak': bool(laptop.get('weak')),
                        'locked': bool(laptop.get('locked_at')), 'payment': laptop.get('block'),
                        'main': laptop['_id'] == v2.main_laptop_id(db, account['_id']),
                        'works_until': _iso(v2.laptop_plan_end(db, account, laptop)),
                        'app_version': laptop.get('app_version'), 'usage_events': len(events),
                        'last_check': (max(events, key=lambda e: e['at'])['check'] if events else None),
                        'last_used': _iso(max((e['at'] for e in events), default=None))})
    audit = [{'at': _iso(a['at']), 'event': a['event'], 'detail': a.get('reference') or a.get('laptop_id') or a.get('reason') or ''}
             for a in sorted(db.lv2_audit.find({'account_id': account['_id']}), key=lambda a: a['at'], reverse=True)[:40]]
    attempts = []
    for doc in db.lv2_renewals.find({'account_id': account['_id']}).sort('cycle_end', -1).limit(6):
        attempts.append({'cycle_end': _iso(doc['cycle_end']), 'state': doc['state'],
                         'attempts': ['%s: %s%s' % (a['n'], a['status'], (' (%s)' % a['reason']) if a.get('reason') else '') for a in doc.get('attempts', [])]})
    return {'account': row, 'payments': payments, 'laptops': laptops, 'audit': audit, 'renewals': attempts}


def payments_csv(db):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['paid_at_utc', 'reference', 'account_name', 'account_email', 'amount_naira', 'channel', 'source', 'status', 'period_end_utc'])
    owners = {a['_id']: a for a in db.lv2_accounts.find({})}
    for payment in sorted(db.lv2_payments.find({}), key=lambda p: p['paid_at']):
        owner = owners.get(payment['account_id'], {})
        writer.writerow([_csv_cell(x) for x in (_iso(payment['paid_at']), payment['reference'], owner.get('name'), owner.get('email'),
                                                _naira(payment.get('amount')), payment.get('channel'), payment.get('source'),
                                                payment.get('status'), _iso(payment['period_end']))])
    return out.getvalue()


# ------------------------------------------------------------------ the two actions that change something
def reverse_payment_action(db, reference, reason, now):
    reason = ' '.join(str(reason or '').split())[:200]
    if len(reason) < 3:
        raise v2.V2Error('Please say why (a few words).', 400)
    account = v2.reverse_payment(db, reference, now, reason)
    if account is None:
        raise v2.V2Error('That payment is not on the list, or was already reversed.', 404)
    return account


def restore_payment_action(db, reference, now):
    """Undoes a reversal (for example a dispute was decided in the business's favour): the payment counts again and the laptops
    that were locked because of it work again."""
    account = v2.unreverse_payment(db, reference, now)
    if account is None:
        raise v2.V2Error('That payment is not on the reversed list.', 404)
    return account


def unlock_laptop_action(db, laptop_id, now):
    v2.clear_laptop_lock(db, str(laptop_id or ''), now)


def clear_lock_action(db, account_id, now):
    account = db.lv2_accounts.find_one({'_id': str(account_id or '')})
    if not account:
        raise v2.V2Error('Account not found.', 404)
    v2.clear_attempts(db, account['email'], account['phone'])
    db.lv2_resets.delete_one({'_id': account['_id']})
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'admin_cleared_lock'})
    return account


# ------------------------------------------------------------------ routes
def register_v2_admin(app, get_db, reauth, now_fn=None, charging_on=lambda: False):
    """Adds the admin routes. `reauth(password)` must say whether the administrator password was typed correctly
    (and handle wrong-password rate limiting). Write endpoints are named v2_admin_* so the site's own admin
    protection (signed in + CSRF token) can be applied to them by name."""
    clock = now_fn or v2.utcnow

    def signed_in():
        return bool(session.get('admin_logged_in'))

    def refuse():
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    def page():
        if not signed_in():
            return redirect(url_for('admin_login'))
        return render_template('laptopseal_v2_admin.html')

    def data():
        if not signed_in():
            return refuse()
        result = overview(get_db(), clock(), request.args.get('search', ''), request.args.get('plan', ''))
        result['charging_on'] = bool(charging_on())
        return jsonify(result)

    def detail(account_id):
        if not signed_in():
            return refuse()
        found = account_detail(get_db(), account_id, clock())
        return (jsonify(found), 200) if found else (jsonify({'success': False, 'error': 'Account not found.'}), 404)

    def export():
        if not signed_in():
            return refuse()
        body = payments_csv(get_db())
        return Response(body, mimetype='text/csv', headers={'Content-Disposition': 'attachment; filename=laptopseal-2.0-payments.csv'})

    def password_ok(payload):
        return reauth(str((payload or {}).get('password') or ''))

    def reverse():
        if not signed_in():
            return refuse()
        payload = request.get_json(silent=True) or {}
        if not password_ok(payload):
            return jsonify({'success': False, 'error': 'The administrator password was not correct.'}), 403
        try:
            account = reverse_payment_action(get_db(), payload.get('reference'), payload.get('reason'), clock())
        except v2.V2Error as error:
            return jsonify({'success': False, 'error': error.message}), error.status
        return jsonify({'success': True, 'plan_ends': _iso(account.get('access_until'))})

    def restore():
        if not signed_in():
            return refuse()
        payload = request.get_json(silent=True) or {}
        if not password_ok(payload):
            return jsonify({'success': False, 'error': 'The administrator password was not correct.'}), 403
        try:
            account = restore_payment_action(get_db(), payload.get('reference'), clock())
        except v2.V2Error as error:
            return jsonify({'success': False, 'error': error.message}), error.status
        return jsonify({'success': True, 'plan_ends': _iso(account.get('access_until'))})

    def unlock_laptop():
        if not signed_in():
            return refuse()
        payload = request.get_json(silent=True) or {}
        if not password_ok(payload):
            return jsonify({'success': False, 'error': 'The administrator password was not correct.'}), 403
        try:
            unlock_laptop_action(get_db(), payload.get('laptop_id'), clock())
        except v2.V2Error as error:
            return jsonify({'success': False, 'error': error.message}), error.status
        return jsonify({'success': True})

    def clear_lock():
        if not signed_in():
            return refuse()
        payload = request.get_json(silent=True) or {}
        if not password_ok(payload):
            return jsonify({'success': False, 'error': 'The administrator password was not correct.'}), 403
        try:
            clear_lock_action(get_db(), payload.get('account_id'), clock())
        except v2.V2Error as error:
            return jsonify({'success': False, 'error': error.message}), error.status
        return jsonify({'success': True})

    base = '/victor-admin/laptopseal-v2'
    app.add_url_rule(base, endpoint='v2_admin_page', view_func=page)
    app.add_url_rule(base + '/data', endpoint='v2_admin_data', view_func=data)
    app.add_url_rule(base + '/account/<account_id>', endpoint='v2_admin_account', view_func=detail)
    app.add_url_rule(base + '/payments.csv', endpoint='v2_admin_payments_csv', view_func=export)
    app.add_url_rule(base + '/reverse-payment', endpoint='v2_admin_reverse_payment', view_func=reverse, methods=['POST'])
    app.add_url_rule(base + '/clear-lock', endpoint='v2_admin_clear_lock', view_func=clear_lock, methods=['POST'])
    app.add_url_rule(base + '/restore-payment', endpoint='v2_admin_restore_payment', view_func=restore, methods=['POST'])
    app.add_url_rule(base + '/unlock-laptop', endpoint='v2_admin_unlock_laptop', view_func=unlock_laptop, methods=['POST'])
