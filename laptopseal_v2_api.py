"""LaptopSeal 2.0 web API (/api/v2/...). Additive: new routes only, switched on by LAPTOPSEAL_LICENSING_MODE=v2.

The old licensing routes are not touched. While the mode is anything other than "v2" every route here answers 404.
"""
import datetime as dt
import hmac
import html
import json
import os
import urllib.error
import urllib.request

from flask import Blueprint, jsonify, request
from werkzeug.exceptions import HTTPException

import laptopseal_v2 as v2
import laptopseal_v2_scheduler as scheduler

PREFIX = '/api/v2'
MAX_REQUEST_BYTES = 256 * 1024
HOUR = dt.timedelta(hours=1)


class PaystackClient:
    """The two Paystack calls we need. The secret key comes only from the environment."""

    def _call(self, method, path, payload=None):
        secret = os.environ.get('PAYSTACK_SECRET_KEY', '')
        if not secret:
            raise RuntimeError('Paystack is not configured.')
        request_ = urllib.request.Request(
            'https://api.paystack.co' + path, method=method,
            data=json.dumps(payload).encode('utf-8') if payload is not None else None,
            headers={'Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json', 'User-Agent': 'laptopseal-v2/1'})
        with urllib.request.urlopen(request_, timeout=20) as response:
            body = json.loads(response.read().decode('utf-8'))
        if not body.get('status'):
            raise RuntimeError('Paystack refused the request.')
        return body['data']

    def initialize(self, email, amount, reference, channels, metadata):
        return self._call('POST', '/transaction/initialize', {
            'email': email, 'amount': amount, 'currency': 'NGN', 'reference': reference,
            'channels': channels, 'metadata': metadata})

    def verify(self, reference):
        return self._call('GET', '/transaction/verify/' + reference)

    def charge_authorization(self, email, amount, authorization_code, reference, metadata):
        """Charges a card the customer already saved with us (no customer action). Used only by the renewal timer."""
        return self._call('POST', '/transaction/charge_authorization', {
            'email': email, 'amount': amount, 'currency': 'NGN', 'reference': reference,
            'authorization_code': authorization_code, 'metadata': metadata})


def _licensing_on():
    return os.environ.get('LAPTOPSEAL_LICENSING_MODE', 'legacy') == 'v2'


def _lagos(moment):
    return (moment + dt.timedelta(hours=1)).strftime('%d %b %Y, %I:%M %p') + ' (Lagos time)'


def register_v2_api(app, get_db, send_email, *, paystack=None, signing_key_loader=None, now_fn=None):
    """Registers the routes once. Returns a function the Paystack webhook can call for v2 payments."""
    from laptopseal_vendor_api import _signing_key
    paystack = paystack or PaystackClient()
    load_key = signing_key_loader or _signing_key
    clock = now_fn or v2.utcnow
    blueprint = Blueprint('laptopseal_v2', __name__, url_prefix=PREFIX)
    state = {'indexed': None}

    def db():
        database = get_db()
        if state['indexed'] != database.name:
            v2.ensure_indexes(database)
            state['indexed'] = database.name
        return database

    @blueprint.before_request
    def _guard():
        if not _licensing_on():
            return jsonify({'success': False, 'error': 'Not found.'}), 404
        # Nothing here needs a big request. Refusing large ones early stops anyone using these routes to hog memory.
        if request.content_length and request.content_length > MAX_REQUEST_BYTES:
            return jsonify({'success': False, 'error': 'That request is too large.'}), 413

    @blueprint.errorhandler(v2.V2Error)
    def _problem(error):
        body = {'success': False, 'error': error.message}
        if error.code:
            body['code'] = error.code
        body.update(error.extra)
        return jsonify(body), error.status

    @blueprint.errorhandler(Exception)
    def _unexpected(error):
        """Anything we did not foresee: a plain message for the customer, the details only in our own log."""
        if isinstance(error, HTTPException):
            return error
        app.logger.exception('LaptopSeal 2.0 request failed: %s %s', request.method, request.path)
        return jsonify({'success': False, 'error': 'Something went wrong on our side. Please try again in a moment.'}), 500

    def body():
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def limit(scope, count):
        if not v2.rate_ok(db(), scope, request.remote_addr or 'unknown', count, HOUR, clock()):
            raise v2.V2Error('Too many requests from this connection. Please try again later.', 429, 'rate_limited')

    def summary(account):
        return {'name': account['name'], 'access_until': v2.iso(account.get('access_until')),
                'licence_valid_until': v2.iso(v2.licence_end(account)), 'auto_renew': bool(account.get('auto_renew')),
                'card_last4': (account.get('card') or {}).get('last4'), 'max_laptops': v2.MAX_LAPTOPS}

    def notify_new_laptop(account, laptop, now):
        label = html.escape(laptop.get('label') or 'a laptop')
        places = v2.places_summary(db(), account['_id'], now)
        text = ('A new laptop was activated on your LaptopSeal account.\n\nLaptop: %s\nTime: %s\nNew-laptop places used in your current payments: %d of %d '
                '(removing a laptop does not give its place back)\n\n'
                'If this was not you, open My Account in LaptopSeal and remove the laptop, then change your 5-digit code.'
                % (laptop.get('label') or 'a laptop', _lagos(now), places['places_used'], places['places_total']))
        send_email(account['email'], 'New laptop activated on your LaptopSeal account',
                   '<p>' + html.escape(text).replace('\n', '<br>') + '</p>', text)

    def notify_main(account, kind, label, when):
        label = label or 'a laptop'
        if kind == 'requested':
            text = ('A request was made to make "%s" the main laptop of your LaptopSeal account.\n\nIt will take effect on %s unless it is cancelled '
                    'from the current main laptop (My Account) or you change your 5-digit code.\n\nIf this was you, you do not need to do anything.'
                    % (label, _lagos(when)))
            subject = 'A new main laptop was requested on your LaptopSeal account'
        elif kind == 'taken_over':
            text = '"%s" is now the main laptop of your LaptopSeal account. If this was not you, change your 5-digit code in My Account.' % label
            subject = 'Your LaptopSeal main laptop changed'
        else:
            text = '"%s" is now the main laptop of your LaptopSeal account, handed over from the previous main laptop.' % label
            subject = 'Your LaptopSeal main laptop changed'
        send_email(account['email'], subject, '<p>' + html.escape(text).replace('\n', '<br>') + '</p>', text)

    def licence_payload(account, laptop, licence):
        return {'success': True, 'licence': licence, 'account': summary(account), 'laptop_id': laptop['_id']}

    # ---------------------------------------------------------------- sign-up and payment
    def start_payment(account, channel, now):
        reference, poll_secret = v2.new_intent(db(), account, channel, now)
        try:
            data = paystack.initialize(account['email'], v2.PRICE_KOBO, reference,
                                       ['card'] if channel == 'card' else ['bank_transfer', 'bank', 'ussd'],
                                       {'product': 'laptopseal_v2', 'account_id': account['_id']})
        except Exception:
            raise v2.V2Error('Payments are unavailable right now. Please try again in a few minutes.', 503)
        return {'success': True, 'reference': reference, 'poll_secret': poll_secret,
                'authorization_url': data['authorization_url'],
                'auto_renew_note': 'Your card will be charged again every 30 days until you turn this off in My Account.'
                if channel == 'card' else 'Bank transfer does not renew by itself. We will remind you before it ends.'}

    @blueprint.route('/status')
    def status():
        """Lets the desktop app ask "is the new plan open for business?" (404 while the old system is in charge)."""
        return jsonify({'success': True, 'plan': 'flat', 'price_naira': v2.PRICE_KOBO // 100, 'days': 30, 'max_laptops': v2.MAX_LAPTOPS})

    @blueprint.route('/signup/start', methods=['POST'])
    def signup_start():
        limit('signup', 10)
        data, now = body(), clock()
        device = str(data.get('device') or '')
        if len(device) < 16:
            raise v2.V2Error('Please update LaptopSeal to the latest version and try again.', 400, 'update_needed')
        account = v2.create_pending_account(db(), data.get('name'), data.get('email'), data.get('phone'), data.get('pin'), now, device)
        return jsonify(start_payment(account, data.get('channel'), now))

    @blueprint.route('/pay/renew', methods=['POST'])
    def pay_renew():
        limit('renew', 20)
        data, now = body(), clock()
        account = v2.verify_account_pin(db(), data.get('identifier'), data.get('pin'), now)
        return jsonify(start_payment(account, data.get('channel'), now))

    def confirm_intent(intent, now):
        """Asks Paystack directly. Never trusts what the app or a webhook body claims."""
        try:
            tx = paystack.verify(intent['reference'])
        except Exception:
            return 'pending'
        status = tx.get('status')
        if status == 'success':
            v2.fulfil_intent(db(), intent, tx, now)
            return 'paid'
        # Paystack calls a payment that is still sitting at checkout "abandoned", so that means keep waiting.
        return 'failed' if status in ('failed', 'reversed') else 'pending'

    @blueprint.route('/payment/status', methods=['POST'])
    def payment_status():
        limit('status', 240)
        data, now = body(), clock()
        intent = v2.intent_for_poll(db(), data.get('reference'), data.get('poll_secret'))
        outcome = 'paid' if intent['state'] == 'paid' else confirm_intent(intent, now)
        if outcome != 'paid':
            return jsonify({'success': True, 'state': outcome})
        account = db().lv2_accounts.find_one({'_id': intent['account_id']})
        laptop, _new = v2.activate_laptop(db(), account, data.get('components'), now, data.get('label'),
                                          data.get('app_version'), notify_new_laptop)
        account = db().lv2_accounts.find_one({'_id': account['_id']})
        answer = licence_payload(account, laptop, v2.licence_for(db(), account, laptop, load_key(), now, data.get('components')))
        answer['state'] = 'paid'
        return jsonify(answer)

    def webhook_outcome(transaction):
        """Called by the existing Paystack webhook for payments tagged laptopseal_v2."""
        if not _licensing_on():
            return {'success': True, 'ignored': True}, 200
        reference = str(transaction.get('reference') or '')
        intent = db().lv2_intents.find_one({'reference': reference})
        if not intent:
            return {'success': False, 'error': 'Unknown payment.'}, 404
        if intent['state'] == 'paid':
            return {'success': True, 'duplicate': True}, 200
        try:
            confirm_intent(intent, clock())
        except v2.V2Error:
            return {'success': False, 'error': 'Payment does not match.'}, 400
        return {'success': True}, 200

    # ---------------------------------------------------------------- renewals (called by the outside timer)
    def renewal_link(account, now):
        """A fresh Paystack payment page for a customer who renews by bank transfer. Paying it is confirmed by Paystack's own
        notification, so it works even if LaptopSeal is closed."""
        reference, _secret = v2.new_intent(db(), account, 'transfer', now)
        data = paystack.initialize(account['email'], v2.PRICE_KOBO, reference, ['bank_transfer', 'bank', 'ussd'],
                                   {'product': 'laptopseal_v2', 'account_id': account['_id']})
        return data['authorization_url']

    def timer_refused():
        secret = os.environ.get('LAPTOPSEAL_V2_SCHEDULER_SECRET', '')
        if not secret:
            return jsonify({'success': False, 'error': 'The renewal timer is not configured.'}), 503
        supplied = request.headers.get('X-Scheduler-Secret', '')
        if not hmac.compare_digest(secret.encode('utf-8'), supplied.encode('utf-8')):
            return jsonify({'success': False, 'error': 'Not allowed.'}), 403
        return None

    @blueprint.route('/internal/run-renewals', methods=['POST'])
    def run_renewals():
        refused = timer_refused()
        if refused:
            return refused
        # Cards are only ever charged when this is switched on. Until launch it stays off and the run just reports.
        charging = os.environ.get('LAPTOPSEAL_V2_CHARGING', '') == '1'
        summary = scheduler.run_renewals(db(), paystack, send_email, clock(), charging_enabled=charging, make_link=renewal_link)
        return jsonify(dict(summary, success=True))

    @blueprint.route('/internal/health')
    def timer_health():
        refused = timer_refused()
        if refused:
            return refused
        return jsonify(dict(scheduler.scheduler_status(db(), clock()), success=True))

    def handle_event(payload):
        """Refund and chargeback notices about a 2.0 payment. They are recorded and emailed to the business owner, and
        never change anyone's access by themselves: a person decides (and the payment can then be reversed)."""
        if not _licensing_on():
            return {'success': True, 'ignored': True}, 200
        data = payload.get('data') or {}
        reference = str(data.get('transaction_reference') or (data.get('transaction') or {}).get('reference') or data.get('reference') or '')
        payment = db().lv2_payments.find_one({'reference': reference}) if reference else None
        if not payment:
            return {'success': True, 'ignored': True}, 200
        event = str(payload.get('event') or '')
        db().lv2_audit.insert_one({'at': clock(), 'account_id': payment['account_id'], 'event': 'paystack_' + event,
                                   'reference': reference})
        admin = os.environ.get('LAPTOPSEAL_V2_ADMIN_EMAIL', '')
        if admin:
            try:
                send_email(admin, 'LaptopSeal 2.0: %s on payment %s' % (event, reference),
                           '<p>Paystack reported <b>%s</b> for LaptopSeal payment %s (account %s). Nothing was changed automatically.</p>'
                           '<p>If you decide the money is lost, press <b>Reverse</b> on that payment in the LaptopSeal 2.0 dashboard: the laptops tied to it '
                           'lock. If a dispute is decided in your favour, press <b>Restore payment</b> and they work again.</p>' % (
                               html.escape(event), html.escape(reference), html.escape(payment['account_id'])),
                           'Paystack reported %s for LaptopSeal payment %s (account %s). Nothing was changed automatically. If you decide the '
                           'money is lost, press Reverse on that payment in the LaptopSeal 2.0 dashboard: the laptops tied to it lock. If a '
                           'dispute is decided in your favour, press Restore payment and they work again.' % (
                               event, reference, payment['account_id']))
            except Exception:
                pass
        return {'success': True, 'recorded': True}, 200

    webhook_outcome.on_event = handle_event

    # ---------------------------------------------------------------- sign in and licence
    @blueprint.route('/signin', methods=['POST'])
    def signin():
        limit('signin', 60)
        data, now = body(), clock()
        account, laptop, licence = v2.sign_in(db(), data.get('identifier'), data.get('pin'), data.get('components'), load_key(),
                                              now, notify_new_laptop, data.get('app_version'), data.get('label'))
        return jsonify(licence_payload(db().lv2_accounts.find_one({'_id': account['_id']}), laptop, licence))

    @blueprint.route('/licence/refresh', methods=['POST'])
    def licence_refresh():
        limit('refresh', 120)
        data = body()
        account, laptop, licence = v2.refresh_licence(db(), data.get('licence'), data.get('components'), load_key(), clock(),
                                                      data.get('app_version'), data.get('label'))
        return jsonify(licence_payload(account, laptop, licence))

    @blueprint.route('/licence/check', methods=['POST'])
    def licence_check():
        """The app asks this right before a paid module runs (and now and then while one is running). It is deliberately light:
        one signature check and one read. It answers 401 'removed' / 'laptop_locked' for a laptop that must stop working now.
        The allowance is high because a shop can have many laptops behind one internet connection."""
        limit('check', 6000)
        _account, _laptop = session_from_licence(body())
        return jsonify({'success': True, 'allowed': True})

    # ---------------------------------------------------------------- my account
    def session_from_licence(data):
        return v2.licence_session(db(), data.get('licence'), load_key().public_key(), clock(), ignore_expiry=True)

    @blueprint.route('/account', methods=['POST'])
    def account_view():
        limit('account', 120)
        account, laptop = session_from_licence(body())
        now = clock()
        account = v2.settle_takeover(db(), account['_id'], now, notify_main) or account
        main_id = v2.main_laptop_id(db(), account['_id'])
        def row(d):
            ends = v2.laptop_plan_end(db(), account, d)
            return {'id': d['_id'], 'label': d.get('label') or 'Laptop', 'first_seen': v2.iso(d['first_seen']),
                    'last_seen': v2.iso(d['last_seen']), 'this_laptop': d['_id'] == laptop['_id'],
                    'works_until': v2.iso(ends), 'locked': bool(d.get('locked_at')), 'main': d['_id'] == main_id}
        pending = account.get('main_takeover')
        result = summary(account)
        result.update({'is_main': laptop['_id'] == main_id, 'main_laptop_id': main_id,
                       'main_takeover': ({'laptop_id': pending['laptop_id'], 'label': pending.get('label'), 'ready_at': v2.iso(pending['ready_at']),
                                          'by_this_laptop': pending['laptop_id'] == laptop['_id']} if pending else None),
                       'takeover_wait_hours': int(v2.MAIN_TAKEOVER_DELAY.total_seconds() // 3600)})
        # Places belong to payments: each payment gives 50 new-laptop places for its own 30 days. Removing a laptop does not
        # give its place back, and a laptop the account has used before never needs a new place.
        places = v2.places_summary(db(), account['_id'], now)
        result.update({'success': True, 'email': account['email'],
                       'laptops': [row(d) for d in v2.list_laptops(db(), account['_id'])],
                       'removed_laptops': [row(d) for d in v2.list_removed_laptops(db(), account['_id'])],
                       'laptops_used': places['places_used'], 'places_left': places['places_left'],
                       'places_total': places['places_total'],
                       'blocks': [{'ends': v2.iso(b['ends']), 'places_left': b['left'], 'places': b['places']} for b in places['blocks']]})
        return jsonify(result)

    def pin_checked_session(data):
        account, laptop = session_from_licence(data)
        v2.verify_account_pin(db(), account['email'], data.get('pin'), clock())
        return account, laptop

    @blueprint.route('/account/laptops/remove', methods=['POST'])
    def laptop_remove():
        limit('manage', 60)
        data = body()
        account, laptop = pin_checked_session(data)
        v2.remove_laptop_as(db(), account, laptop, str(data.get('laptop_id') or ''), clock(), notify_main)
        return jsonify({'success': True})

    @blueprint.route('/account/laptops/restore', methods=['POST'])
    def laptop_restore():
        limit('manage', 60)
        data = body()
        account, laptop = pin_checked_session(data)
        v2.restore_laptop_as(db(), account, laptop, str(data.get('laptop_id') or ''), clock(), notify_main)
        return jsonify({'success': True})

    @blueprint.route('/account/main/request', methods=['POST'])
    def main_request():
        limit('manage', 60)
        account, laptop = pin_checked_session(body())
        pending = v2.request_main_takeover(db(), account, laptop, clock(), notify_main)
        return jsonify({'success': True, 'ready_at': v2.iso(pending['ready_at'])})

    @blueprint.route('/account/main/cancel', methods=['POST'])
    def main_cancel():
        limit('manage', 60)
        account, laptop = pin_checked_session(body())
        v2.cancel_main_takeover(db(), account, laptop, clock(), notify_main)
        return jsonify({'success': True})

    @blueprint.route('/account/main/handover', methods=['POST'])
    def main_handover():
        limit('manage', 60)
        data = body()
        account, laptop = pin_checked_session(data)
        v2.hand_over_main(db(), account, laptop, data.get('laptop_id'), clock(), notify_main)
        return jsonify({'success': True})

    @blueprint.route('/account/pin/change', methods=['POST'])
    def pin_change():
        limit('manage', 60)
        data = body()
        account, _laptop = pin_checked_session(data)
        v2.change_pin(db(), account, data.get('new_pin'), clock())
        return jsonify({'success': True})

    @blueprint.route('/account/autorenew', methods=['POST'])
    def autorenew():
        limit('manage', 60)
        data = body()
        account, _laptop = pin_checked_session(data)
        enabled = bool(data.get('enabled'))
        if enabled and not (account.get('card') or {}).get('reusable'):
            raise v2.V2Error('There is no saved card. Pay once by card to turn automatic renewal on.', 409, 'no_card')
        db().lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'auto_renew': enabled}})
        return jsonify({'success': True, 'auto_renew': enabled})

    # ---------------------------------------------------------------- forgotten code
    def send_reset_code(account, code):
        text = 'Your LaptopSeal reset code is %s. It works for 15 minutes. If you did not ask for it, ignore this email.' % code
        send_email(account['email'], 'Your LaptopSeal reset code', '<p>' + html.escape(text) + '</p>', text)

    @blueprint.route('/pin/reset/start', methods=['POST'])
    def reset_start():
        limit('reset', 10)
        try:
            v2.start_pin_reset(db(), body().get('identifier'), clock(), send_reset_code)
        except Exception:
            pass                                # looks the same whatever happened
        return jsonify({'success': True, 'message': 'If that account exists, we have emailed a reset code.'})

    @blueprint.route('/pin/reset/confirm', methods=['POST'])
    def reset_confirm():
        limit('reset', 20)
        data = body()
        v2.confirm_pin_reset(db(), data.get('identifier'), data.get('code'), data.get('new_pin'), clock())
        return jsonify({'success': True})

    # ---------------------------------------------------------------- usage
    @blueprint.route('/usage/upload', methods=['POST'])
    def usage_upload():
        limit('usage', 240)
        data = body()
        _account, laptop = session_from_licence(data)
        return jsonify({'success': True, 'stored': v2.accept_usage(db(), laptop, data.get('events'), clock())})

    app.register_blueprint(blueprint)
    return webhook_outcome
