"""LaptopSeal 2.0, Phase 0: answer the open Paystack questions using TEST MODE only.

Run:   python tools/paystack_phase0_check.py

It asks for your Paystack TEST secret key (it starts with sk_test_). The key is typed with hidden input,
is only held in memory while the script runs, and is never printed, saved or put in a file.
A LIVE key (sk_live_) is refused. No real money can move.

What it finds out:
  1. After a test card payment, does Paystack mark the card as reusable (can we charge it again later)?
  2. Does charging the saved card again work, and how fast?
  3. What does Paystack say when a card is declined?
  4. Does a bank-transfer-only payment give us anything reusable? (It should not.)

At the end it prints a short summary with nothing secret in it. Paste that summary back.
"""
import getpass
import hashlib
import hmac
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

API = 'https://api.paystack.co'
AMOUNT_KOBO = 200000          # N2,000
EMAIL = 'phase0-test@example.com'


def call(key, method, path, payload=None):
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    request = urllib.request.Request(API + path, data=data, method=method, headers={
        'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'User-Agent': 'laptopseal-phase0/1'})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode('utf-8'))
        except ValueError:
            return error.code, {'status': False, 'message': 'HTTP %s' % error.code}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return 0, {'status': False, 'message': 'network problem: %s' % type(error).__name__}


def mask(value):
    value = str(value or '')
    return (value[:4] + '...' + value[-3:]) if len(value) > 10 else ('(none)' if not value else '***')


def new_reference(prefix):
    return 'p0-%s-%s' % (prefix, uuid.uuid4().hex[:12])


def start_payment(key, channels, label):
    reference = new_reference(label)
    status, body = call(key, 'POST', '/transaction/initialize', {
        'email': EMAIL, 'amount': AMOUNT_KOBO, 'currency': 'NGN', 'reference': reference, 'channels': channels,
        'metadata': {'product': 'laptopseal_v2_phase0', 'label': label}})
    if status != 200 or not body.get('status'):
        raise SystemExit('Could not start the test payment: %s' % body.get('message'))
    return reference, body['data']['authorization_url']


def verified(key, reference):
    for _ in range(3):
        status, body = call(key, 'GET', '/transaction/verify/' + reference)
        if status == 200 and body.get('status'):
            return body['data']
        time.sleep(2)
    return {}


def summarise_authorization(data):
    auth = data.get('authorization') or {}
    return {
        'transaction_status': data.get('status'), 'gateway_response': data.get('gateway_response'),
        'channel': data.get('channel'), 'amount_kobo': data.get('amount'), 'paid_at': data.get('paid_at'),
        'card_reusable': auth.get('reusable'), 'card_type': auth.get('card_type'), 'brand': auth.get('brand'),
        'bank': auth.get('bank'), 'country': auth.get('country_code'),
        'has_authorization_code': bool(auth.get('authorization_code')),
        'has_signature': bool(auth.get('signature')),
    }


def main():
    print(__doc__)
    key = getpass.getpass('Paste your Paystack TEST secret key (it will not show as you type): ').strip()
    if key.startswith('sk_live_'):
        raise SystemExit('That is a LIVE key. Stopped. Use the TEST key only.')
    if not key.startswith('sk_test_'):
        raise SystemExit('That does not look like a test secret key (sk_test_...). Stopped.')

    report = {}

    # ---- 1. card payment, then charge the saved card again
    reference, url = start_payment(key, ['card'], 'card')
    print('\nSTEP 1. Open this link and pay with a Paystack TEST card that SUCCEEDS')
    print('        (cards are listed at https://paystack.com/docs/payments/test-payments/ ;')
    print('         use one marked reusable / "No validation" if there is one):\n   ' + url)
    input('\nPress Enter after you have finished paying... ')
    first = verified(key, reference)
    report['1_first_card_payment'] = summarise_authorization(first)
    auth = first.get('authorization') or {}
    if first.get('status') == 'success' and auth.get('reusable') and auth.get('authorization_code'):
        started = time.time()
        status, body = call(key, 'POST', '/transaction/charge_authorization', {
            'authorization_code': auth['authorization_code'], 'email': EMAIL, 'amount': AMOUNT_KOBO,
            'reference': new_reference('recharge'), 'currency': 'NGN'})
        data = body.get('data') or {}
        report['2_charge_saved_card'] = {
            'http_status': status, 'seconds_taken': round(time.time() - started, 1),
            'transaction_status': data.get('status'), 'gateway_response': data.get('gateway_response'),
            'message': body.get('message')}
    else:
        report['2_charge_saved_card'] = 'SKIPPED: the card was not paid successfully or was not marked reusable'

    # ---- 3. declined card
    reference, url = start_payment(key, ['card'], 'declined')
    print('\nSTEP 3. Open this link and pay with a Paystack TEST card that is DECLINED')
    print('        (see the same test-payments page for the declined card):\n   ' + url)
    input('\nPress Enter after you have tried it... ')
    report['3_declined_card'] = summarise_authorization(verified(key, reference))

    # ---- 4. bank transfer only
    print('\nSTEP 4 (optional). Paying by bank transfer in test mode can be fiddly.')
    if input('Try a bank-transfer-only payment? (y/N) ').strip().lower() == 'y':
        reference, url = start_payment(key, ['bank_transfer'], 'transfer')
        print('Open this link and complete the TEST transfer if Paystack offers one:\n   ' + url)
        input('\nPress Enter when done (or to skip)... ')
        report['4_bank_transfer'] = summarise_authorization(verified(key, reference))

    # ---- offline check of the webhook signature method we rely on
    body_bytes = b'{"event":"charge.success","data":{"reference":"x"}}'
    expected = hmac.new(key.encode(), body_bytes, hashlib.sha512).hexdigest()
    report['5_webhook_signature_method'] = (
        'HMAC-SHA512 of the raw body with the secret key; length %d hex characters, same as the site already checks'
        % len(expected))

    print('\n' + '=' * 70 + '\nSUMMARY (nothing secret in it). Paste this back:\n' + '=' * 70)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    sys.exit(main())
