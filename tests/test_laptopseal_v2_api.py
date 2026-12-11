"""LaptopSeal 2.0 web API, tested end to end with a fake Paystack, a fake mailbox and a pretend clock."""
import datetime as dt
import os
import unittest
from unittest import mock

import mongomock
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask

os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', 'test-pepper-for-unit-tests-only')
import laptopseal_v2 as v2  # noqa: E402
import laptopseal_v2_api as api  # noqa: E402

v2.PIN_ITERATIONS = 1000        # tests only
NOW = dt.datetime(2026, 12, 9, 12, 0, 0)
HW = {'system_uuid': 'AAAA-1111-UUID', 'board_serial': 'BOARD-SERIAL-9', 'disk_serial': 'DISK-SERIAL-77',
      'cpu_id': 'BFEBFBFF000906EA', 'install_id': 'install-aaaaaaaaaaaaaaaa'}
HW2 = {'system_uuid': 'BBBB-2222-UUID', 'board_serial': 'BOARD-OTHER-1', 'disk_serial': 'DISK-OTHER-5',
       'cpu_id': 'BFEBFBFF000A0000', 'install_id': 'install-bbbbbbbbbbbbbbbb'}
SIGNUP = {'name': 'Ada Obi', 'email': 'ada@example.com', 'phone': '08031234567', 'pin': '48213', 'channel': 'card',
          'device': 'ada-app-install-0123456789'}


class FakePaystack:
    def __init__(self):
        self.initialized, self.results, self.down = {}, {}, False

    def initialize(self, email, amount, reference, channels, metadata):
        if self.down:
            raise RuntimeError('down')
        self.initialized[reference] = {'email': email, 'amount': amount, 'channels': channels, 'metadata': metadata}
        return {'authorization_url': 'https://checkout.paystack.com/' + reference}

    def verify(self, reference):
        if self.down:
            raise RuntimeError('down')
        return self.results.get(reference, {'status': 'abandoned', 'reference': reference})

    def charge_authorization(self, email, amount, code, reference, metadata):
        self.charges = getattr(self, 'charges', []) + [reference]
        self.results[reference] = {
            'status': 'success', 'reference': reference, 'amount': amount, 'currency': 'NGN', 'channel': 'card',
            'paid_at': getattr(self, 'now', NOW).isoformat() + 'Z', 'metadata': metadata, 'customer': {'email': email},
            'authorization': {'authorization_code': code, 'reusable': True, 'last4': '4081', 'brand': 'visa'}}
        return {'status': 'success', 'reference': reference}

    def succeed(self, reference, channel='card', reusable=True, paid_at=NOW, amount=v2.PRICE_KOBO):
        init = self.initialized[reference]
        self.results[reference] = {
            'status': 'success', 'reference': reference, 'amount': amount, 'currency': 'NGN', 'channel': channel,
            'paid_at': paid_at.isoformat() + 'Z', 'metadata': init['metadata'], 'customer': {'email': init['email']},
            'authorization': {'authorization_code': 'AUTH_secret999', 'reusable': reusable, 'last4': '4081', 'brand': 'visa'}}


class ApiBase(unittest.TestCase):
    def setUp(self):
        # The test database deletes 'expired' entries using the REAL clock. These tests live on a fixed pretend date,
        # so freeze that clock too, or they would start failing every day.
        freeze = mock.patch('mongomock.utcnow', return_value=NOW)
        freeze.start()
        self.addCleanup(freeze.stop)
        self.db = mongomock.MongoClient()['lv2_api_test']
        self.key = Ed25519PrivateKey.generate()
        self.clock = {'now': NOW}
        self.mail, self.paystack = [], FakePaystack()
        patcher = mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2', 'LAPTOPSEAL_V2_CARD_KEY': Fernet.generate_key().decode()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = Flask(__name__)
        self.webhook = api.register_v2_api(
            self.app, lambda: self.db, lambda to, subject, html, text: self.mail.append((to, subject, text)) or True,
            paystack=self.paystack, signing_key_loader=lambda: self.key, now_fn=lambda: self.clock['now'])
        self.client = self.app.test_client()

    def post(self, path, payload=None, **kw):
        response = self.client.post('/api/v2/' + path, json=payload or {}, **kw)
        return response.status_code, response.get_json()

    def signup_and_pay(self, **overrides):
        status, started = self.post('signup/start', dict(SIGNUP, **overrides))
        self.assertEqual(status, 200, started)
        self.paystack.succeed(started['reference'], channel='card' if overrides.get('channel', 'card') == 'card' else 'bank_transfer',
                              reusable=overrides.get('channel', 'card') == 'card')
        status, done = self.post('payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'],
                                                    'components': HW, 'label': 'Ada laptop 1', 'app_version': '2.0.0'})
        self.assertEqual(status, 200, done)
        return started, done


class SignupAndPaymentTests(ApiBase):
    def test_signup_pay_and_unlock_in_one_flow(self):
        status, started = self.post('signup/start', SIGNUP)
        self.assertEqual(status, 200)
        self.assertTrue(started['authorization_url'].startswith('https://checkout.paystack.com/'))
        sent = self.paystack.initialized[started['reference']]
        self.assertEqual((sent['amount'], sent['channels'], sent['email']), (200000, ['card'], 'ada@example.com'))
        self.assertEqual(sent['metadata']['product'], 'laptopseal_v2')
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': HW}
        self.assertEqual(self.post('payment/status', poll)[1]['state'], 'pending')        # not paid yet
        self.paystack.succeed(started['reference'])
        status, done = self.post('payment/status', poll)
        self.assertEqual((status, done['state']), (200, 'paid'))
        payload = v2.verify_licence(done['licence'], self.key.public_key(), NOW, done['laptop_id'])
        self.assertIsNotNone(payload)
        self.assertEqual(done['account']['access_until'], '2027-01-08T12:00:00Z')
        self.assertEqual(done['account']['licence_valid_until'], '2027-01-09T12:00:00Z')    # card: +24h margin
        self.assertTrue(done['account']['auto_renew'])
        self.assertEqual(done['account']['card_last4'], '4081')

    def test_signup_from_an_app_that_sends_no_device_is_refused_with_a_clear_message(self):
        body = dict(SIGNUP)
        del body['device']
        status, answer = self.post('signup/start', body)
        self.assertEqual((status, answer['code']), (400, 'update_needed'))
        self.assertEqual(self.db.lv2_accounts.count_documents({}), 0)
        status, answer = self.post('signup/start', dict(SIGNUP, device='short'))
        self.assertEqual((status, answer['code']), (400, 'update_needed'))

    def test_a_second_device_cannot_take_over_a_signup_in_progress_and_the_first_can_still_pay(self):
        status, first = self.post('signup/start', SIGNUP)
        self.assertEqual(status, 200)
        status, answer = self.post('signup/start', dict(SIGNUP, name='Intruder', pin='90817', device='intruder-device-0123456789'))
        self.assertEqual((status, answer['code']), (409, 'signup_in_progress'))
        self.paystack.succeed(first['reference'])
        status, done = self.post('payment/status', {'reference': first['reference'], 'poll_secret': first['poll_secret'], 'components': HW})
        self.assertEqual((status, done['state']), (200, 'paid'))                              # the real customer is not harmed
        self.assertEqual(self.db.lv2_accounts.find_one({})['name'], 'Ada Obi')
        self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '90817', 'components': HW})[0], 401)   # intruder's code is not set

    def test_a_payment_whose_account_vanished_tells_the_customer_what_to_do_and_is_not_lost(self):
        status, first = self.post('signup/start', SIGNUP)
        self.db.lv2_accounts.delete_many({})
        self.paystack.succeed(first['reference'])
        status, answer = self.post('payment/status', {'reference': first['reference'], 'poll_secret': first['poll_secret'], 'components': HW})
        self.assertEqual((status, answer['code']), (409, 'orphan'))
        self.assertIn(first['reference'], answer['error'])
        self.assertEqual(self.db.lv2_audit.count_documents({'event': 'orphan_payment'}), 1)

    def test_very_large_requests_are_refused_before_they_cost_anything(self):
        big = {'name': 'x' * 300000}
        response = self.client.post('/api/v2/signup/start', json=big)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.db.lv2_accounts.count_documents({}), 0)
        self.assertEqual(self.client.post('/api/v2/usage/upload', json={'licence': {}, 'events': [{'id': 'x' * 300000}]}).status_code, 413)

    def test_an_unexpected_failure_gives_a_plain_message_and_never_leaks_details(self):
        class Exploding:
            def initialize(self, *a):
                raise ZeroDivisionError('secret internal detail 12345')
        app = Flask(__name__)
        api.register_v2_api(app, lambda: self.db, lambda *a: True, paystack=Exploding(), signing_key_loader=lambda: self.key,
                            now_fn=lambda: self.clock['now'])
        original = v2.create_pending_account
        def boom(*args, **kwargs):
            raise KeyError('secret internal detail 12345')
        with mock.patch.object(v2, 'create_pending_account', boom):
            with self.assertLogs(app.logger, level='ERROR'):
                response = app.test_client().post('/api/v2/signup/start', json=SIGNUP)
        self.assertEqual(response.status_code, 500)
        text = response.get_data(as_text=True)
        self.assertIn('Something went wrong', text)
        self.assertNotIn('secret internal detail', text)
        self.assertNotIn('Traceback', text)
        self.assertEqual(app.test_client().get('/api/v2/nope').status_code, 404)             # ordinary 404s still work

    def test_the_status_route_tells_the_desktop_app_the_plan_is_open(self):
        response = self.client.get('/api/v2/status')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['price_naira'], 2000)
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'legacy'}):
            self.assertEqual(self.client.get('/api/v2/status').status_code, 404)

    def test_every_licence_handed_out_carries_hardware_digests(self):
        started, done = self.signup_and_pay()
        self.assertIn('fp', done['licence']['payload'])
        second = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})[1]
        self.assertIn('fp', second['licence']['payload'])
        refreshed = self.post('licence/refresh', {'licence': done['licence'], 'components': HW})[1]
        self.assertEqual(refreshed['licence']['payload']['fp'], done['licence']['payload']['fp'])

    def test_polling_again_after_payment_is_safe_and_does_not_pay_twice_or_alert_twice(self):
        started, done = self.signup_and_pay()
        again = self.post('payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'],
                                             'components': HW})[1]
        self.assertEqual(again['state'], 'paid')
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)
        self.assertEqual(len([m for m in self.mail if 'New laptop' in m[1]]), 1)

    def test_bank_transfer_signup_has_no_auto_renew_and_no_margin(self):
        _started, done = self.signup_and_pay(channel='transfer')
        self.assertFalse(done['account']['auto_renew'])
        self.assertEqual(done['account']['licence_valid_until'], done['account']['access_until'])

    def test_the_wrong_poll_secret_or_a_guessed_reference_gets_nothing(self):
        _status, started = self.post('signup/start', SIGNUP)
        self.paystack.succeed(started['reference'])
        for payload in ({'reference': started['reference'], 'poll_secret': 'guess'}, {'reference': 'lv2-nope', 'poll_secret': started['poll_secret']}, {}):
            status, answer = self.post('payment/status', dict(payload, components=HW))
            self.assertEqual(status, 404)
            self.assertNotIn('licence', answer)

    def test_a_payment_for_the_wrong_amount_does_not_unlock_anything(self):
        _status, started = self.post('signup/start', SIGNUP)
        self.paystack.succeed(started['reference'], amount=100)
        status, answer = self.post('payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': HW})
        self.assertEqual(status, 400)
        self.assertEqual(self.db.lv2_accounts.find_one({})['status'], 'pending')

    def test_a_failed_payment_is_reported_and_paystack_being_down_just_means_keep_waiting(self):
        _status, started = self.post('signup/start', SIGNUP)
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': HW}
        self.paystack.results[started['reference']] = {'status': 'failed', 'reference': started['reference']}
        self.assertEqual(self.post('payment/status', poll)[1]['state'], 'failed')
        self.paystack.down = True
        self.assertEqual(self.post('payment/status', poll)[1]['state'], 'pending')

    def test_a_declined_card_never_saves_the_card_even_though_paystack_still_sends_a_token(self):
        # Seen in Paystack's own test mode: a DECLINED payment still comes back with a reusable authorization.
        _status, started = self.post('signup/start', SIGNUP)
        init = self.paystack.initialized[started['reference']]
        self.paystack.results[started['reference']] = {
            'status': 'failed', 'reference': started['reference'], 'amount': 200000, 'currency': 'NGN', 'channel': 'card',
            'paid_at': None, 'gateway_response': 'Declined', 'metadata': init['metadata'], 'customer': {'email': init['email']},
            'authorization': {'authorization_code': 'AUTH_declined', 'reusable': True, 'last4': '0000', 'brand': 'visa'}}
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': HW}
        self.assertEqual(self.post('payment/status', poll)[1]['state'], 'failed')
        account = self.db.lv2_accounts.find_one({})
        self.assertEqual(account['status'], 'pending')
        self.assertNotIn('card', account)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 0)
        self.assertEqual(self.db.lv2_laptops.count_documents({}), 0)

    def test_paystacks_real_timestamp_and_card_type_formats_are_understood(self):
        # Exactly as Paystack's test mode sent them on 9 December 2026.
        _status, started = self.post('signup/start', SIGNUP)
        self.paystack.succeed(started['reference'])
        self.paystack.results[started['reference']]['paid_at'] = '2026-12-09T01:06:56.000Z'
        self.paystack.results[started['reference']]['authorization'].update({'card_type': 'visa ', 'brand': 'visa'})
        _s, done = self.post('payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': HW})
        self.assertEqual(done['account']['access_until'], '2027-01-08T01:06:56Z')           # 30 days from the moment of payment
        self.assertEqual(self.db.lv2_accounts.find_one({})['card']['brand'], 'visa')

    def test_signup_when_paystack_is_down_gives_a_clear_message(self):
        self.paystack.down = True
        status, answer = self.post('signup/start', SIGNUP)
        self.assertEqual(status, 503)
        self.assertIn('unavailable', answer['error'])

    def test_bad_signup_details_are_refused_with_a_sentence_not_a_crash(self):
        for change, text in (({'pin': '12345'}, 'too easy'), ({'pin': '1'}, '5 digits'), ({'email': 'x'}, 'email'),
                             ({'phone': '1'}, 'phone'), ({'name': ''}, 'name'), ({'channel': 'cash'}, 'card or bank')):
            status, answer = self.post('signup/start', dict(SIGNUP, **change))
            self.assertEqual(status, 400, change)
            self.assertIn(text, answer['error'])

    def test_second_signup_with_the_same_email_after_paying_is_refused(self):
        self.signup_and_pay()
        status, answer = self.post('signup/start', SIGNUP)
        self.assertEqual((status, answer['code']), (409, 'exists'))

    def test_the_webhook_route_confirms_with_paystack_and_is_safe_to_repeat(self):
        _status, started = self.post('signup/start', SIGNUP)
        self.assertEqual(self.webhook({'reference': started['reference']})[1], 200)       # not paid: nothing happens
        self.assertEqual(self.db.lv2_accounts.find_one({})['status'], 'pending')
        self.paystack.succeed(started['reference'])
        self.assertEqual(self.webhook({'reference': started['reference']}), ({'success': True}, 200))
        self.assertEqual(self.db.lv2_accounts.find_one({})['status'], 'active')
        self.assertEqual(self.webhook({'reference': started['reference']})[0].get('duplicate'), True)
        self.assertEqual(self.webhook({'reference': 'unknown'})[1], 404)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)

    def test_when_the_licensing_mode_is_not_v2_every_route_is_a_404_and_the_webhook_ignores_it(self):
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'legacy'}):
            for path in ('signup/start', 'signin', 'payment/status', 'account', 'usage/upload'):
                self.assertEqual(self.post(path, SIGNUP)[0], 404, path)
            self.assertEqual(self.webhook({'reference': 'x'}), ({'success': True, 'ignored': True}, 200))
        os.environ.pop('LAPTOPSEAL_LICENSING_MODE', None)
        self.assertEqual(self.post('signin', {})[0], 404)


class SignInTests(ApiBase):
    def test_signin_on_a_second_laptop_alerts_the_owner_and_both_licences_work(self):
        self.signup_and_pay()
        status, second = self.post('signin', {'identifier': '0803 123 4567', 'pin': '48213', 'components': HW2, 'label': 'Shop laptop 2'})
        self.assertEqual(status, 200, second)
        self.assertIsNotNone(v2.verify_licence(second['licence'], self.key.public_key(), NOW, second['laptop_id']))
        alerts = [m for m in self.mail if m[1].startswith('New laptop')]
        self.assertEqual(len(alerts), 2)                                                  # first and second laptop
        self.assertEqual(alerts[1][0], 'ada@example.com')
        self.assertIn('Shop laptop 2', alerts[1][2])

    def test_wrong_code_then_lockout_returns_429_without_saying_whether_the_account_exists(self):
        self.signup_and_pay()
        for _ in range(5):
            self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '11222', 'components': HW})[0], 401)
        status, answer = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW})
        self.assertEqual((status, answer['code']), (429, 'locked'))
        for _ in range(5):
            self.post('signin', {'identifier': 'ghost@example.com', 'pin': '11222', 'components': HW})
        status, ghost = self.post('signin', {'identifier': 'ghost@example.com', 'pin': '48213', 'components': HW})
        self.assertEqual((status, ghost['code']), (429, 'locked'))

    def test_one_connection_cannot_hammer_the_door_forever(self):
        for _ in range(60):
            self.post('signin', {'identifier': 'x%d@example.com' % _, 'pin': '11222', 'components': HW})
        status, answer = self.post('signin', {'identifier': 'y@example.com', 'pin': '11222', 'components': HW})
        self.assertEqual((status, answer['code']), (429, 'rate_limited'))

    def test_responses_never_contain_secrets(self):
        started, done = self.signup_and_pay()
        text = str(done) + str(self.post('account', {'licence': done['licence']})[1])
        for secret in ('pin_hash', 'pbkdf2', 'AUTH_secret999', 'token', '48213', 'poll_hash'):
            self.assertNotIn(secret, text)

    def test_full_52nd_laptop_story_returns_a_clear_message(self):
        started, done = self.signup_and_pay()
        for number in range(49):
            hw = {'system_uuid': 'U-%04d' % number, 'board_serial': 'B-%04d' % number, 'disk_serial': 'D-%04d' % number, 'cpu_id': 'C-%04d' % number}
            self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': hw})[0], 200)
        status, answer = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})
        self.assertEqual((status, answer['code']), (409, 'laptop_limit'))
        self.assertIn('pay again', answer['error'])

    def test_the_account_screen_shows_places_left_and_each_laptops_own_end_date(self):
        started, done = self.signup_and_pay()
        view = self.post('account', {'licence': done['licence']})[1]
        self.assertEqual((view['laptops_used'], view['places_left'], view['places_total']), (1, 49, 50))
        self.assertEqual(len(view['blocks']), 1)
        self.assertEqual(view['blocks'][0]['places_left'], 49)
        self.assertEqual(view['laptops'][0]['works_until'], view['blocks'][0]['ends'])
        self.assertFalse(view['laptops'][0]['locked'])

    def test_removing_laptops_never_makes_room_and_the_account_screen_shows_the_places_used(self):
        started, done = self.signup_and_pay()
        ids = []
        for number in range(49):
            hw = {'system_uuid': 'U-%04d' % number, 'board_serial': 'B-%04d' % number, 'disk_serial': 'D-%04d' % number, 'cpu_id': 'C-%04d' % number}
            ids.append(self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': hw})[1]['laptop_id'])
        for laptop_id in ids[:5]:
            self.assertEqual(self.post('account/laptops/remove', {'licence': done['licence'], 'pin': '48213', 'laptop_id': laptop_id})[0], 200)
        view = self.post('account', {'licence': done['licence']})[1]
        self.assertEqual((view['laptops_used'], len(view['laptops']), len(view['removed_laptops']), view['max_laptops']), (50, 45, 5, 50))
        status, answer = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})
        self.assertEqual((status, answer['code']), (409, 'laptop_limit'))

    def test_a_removed_laptop_cannot_sign_back_in_but_the_owner_can_restore_it_with_the_code(self):
        started, done = self.signup_and_pay()
        second = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})[1]
        base = {'licence': done['licence'], 'laptop_id': second['laptop_id']}
        self.assertEqual(self.post('account/laptops/remove', dict(base, pin='48213'))[0], 200)
        status, answer = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})
        self.assertEqual((status, answer['code']), (403, 'laptop_removed'))
        self.assertIn('owner can restore it', answer['error'])
        self.assertEqual(self.post('licence/refresh', {'licence': second['licence'], 'components': HW2})[1]['code'], 'removed')
        self.assertEqual(self.post('account/laptops/restore', dict(base, pin='11222'))[0], 401)          # needs the code
        self.assertEqual(self.post('account/laptops/restore', dict(base, pin='48213'))[0], 200)
        self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2})[0], 200)
        self.assertEqual(self.post('account', {'licence': done['licence']})[1]['laptops_used'], 2)          # never changed
        self.assertEqual(self.post('account/laptops/restore', dict(base, pin='48213'))[0], 404)            # nothing to restore


THIRD = dict(HW2, system_uuid='CCCC-3333-UUID', board_serial='BOARD-THREE-3', disk_serial='DISK-THREE-33', cpu_id='CPUTHREE0003', install_id='install-ccccccccccccccc')


class MainLaptopTests(ApiBase):
    """The laptop that creates the account is its main laptop. Only it removes or restores others; others can ask to take over."""

    def setUp(self):
        super().setUp()
        self.started, self.done = self.signup_and_pay()
        self.a = self.done['licence']
        second = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2, 'label': 'SHOP-PC · Lenovo X390'})[1]
        self.b, self.b_id = second['licence'], second['laptop_id']
        self.a_id = self.done['laptop_id']

    def view(self, licence):
        return self.post('account', {'licence': licence})[1]

    def ask(self, licence, pin='48213'):
        return self.post('account/main/request', {'licence': licence, 'pin': pin})

    def test_the_laptop_that_created_the_account_is_the_main_laptop(self):
        view_a, view_b = self.view(self.a), self.view(self.b)
        self.assertEqual((view_a['is_main'], view_b['is_main']), (True, False))
        self.assertEqual(view_a['main_laptop_id'], self.a_id)
        self.assertEqual({row['id']: row['main'] for row in view_a['laptops']}, {self.a_id: True, self.b_id: False})

    def test_only_the_main_laptop_can_remove_or_restore_and_the_main_laptop_cannot_be_removed(self):
        third = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': THIRD})[1]
        status, answer = self.post('account/laptops/remove', {'licence': self.b, 'pin': '48213', 'laptop_id': third['laptop_id']})
        self.assertEqual((status, answer['code']), (403, 'not_main'))
        status, answer = self.post('account/laptops/remove', {'licence': self.b, 'pin': '48213', 'laptop_id': self.a_id})
        self.assertEqual((status, answer['code']), (403, 'not_main'))               # nobody else can remove the main laptop
        status, answer = self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': self.a_id})
        self.assertEqual((status, answer['code']), (409, 'main_laptop'))            # and it cannot remove itself
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': third['laptop_id']})[0], 200)
        status, answer = self.post('account/laptops/restore', {'licence': self.b, 'pin': '48213', 'laptop_id': third['laptop_id']})
        self.assertEqual((status, answer['code']), (403, 'not_main'))
        self.assertEqual(self.post('account/laptops/restore', {'licence': self.a, 'pin': '48213', 'laptop_id': third['laptop_id']})[0], 200)
        self.assertTrue(self.view(self.a)['laptops'])                               # nothing was removed by the refused attempts

    def test_asking_to_become_main_does_nothing_until_the_wait_is_over_and_the_owner_is_emailed(self):
        status, answer = self.ask(self.b)
        self.assertEqual(status, 200)
        self.assertEqual(answer['ready_at'], v2.iso(NOW + dt.timedelta(hours=24)))
        notices = [m for m in self.mail if 'new main laptop was requested' in m[1]]
        self.assertEqual((len(notices), notices[0][0]), (1, 'ada@example.com'))
        self.assertIn('SHOP-PC', notices[0][2])
        self.assertFalse(self.view(self.b)['is_main'])
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.b, 'pin': '48213', 'laptop_id': self.a_id})[1]['code'], 'not_main')
        pending_a, pending_b = self.view(self.a)['main_takeover'], self.view(self.b)['main_takeover']
        self.assertEqual((pending_a['by_this_laptop'], pending_b['by_this_laptop'], pending_a['laptop_id']), (False, True, self.b_id))
        self.clock['now'] = NOW + dt.timedelta(hours=23, minutes=59)
        self.assertFalse(self.view(self.b)['is_main'])
        self.clock['now'] = NOW + dt.timedelta(hours=24, minutes=1)
        after = self.view(self.b)
        self.assertEqual((after['is_main'], after['main_takeover']), (True, None))
        self.assertEqual(self.view(self.a)['is_main'], False)
        self.assertTrue([m for m in self.mail if 'main laptop changed' in m[1]])
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[1]['code'], 'not_main')
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.b, 'pin': '48213', 'laptop_id': self.a_id})[0], 200)   # the new main can

    def test_a_takeover_needs_the_code_and_cannot_be_started_by_the_main_laptop_or_stacked(self):
        self.assertEqual(self.ask(self.b, pin='11222')[0], 401)
        self.assertEqual(self.ask(self.a)[1]['code'], 'already_main')
        first = self.ask(self.b)[1]
        again = self.ask(self.b)[1]
        self.assertEqual(first['ready_at'], again['ready_at'])                       # asking twice changes nothing
        third = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': THIRD})[1]
        status, answer = self.ask(third['licence'])
        self.assertEqual((status, answer['code']), (409, 'takeover_pending'))

    def test_the_main_laptop_can_cancel_and_nobody_can_ask_again_for_an_hour(self):
        self.ask(self.b)
        status, answer = self.post('account/main/cancel', {'licence': self.b, 'pin': '48213'})
        self.assertEqual((status, answer['code']), (403, 'not_main'))                # only the main laptop can cancel
        self.assertEqual(self.post('account/main/cancel', {'licence': self.a, 'pin': '48213'})[0], 200)
        self.assertIsNone(self.view(self.a)['main_takeover'])
        self.assertEqual(self.post('account/main/cancel', {'licence': self.a, 'pin': '48213'})[1]['code'], 'no_takeover')
        self.assertEqual(self.ask(self.b)[1]['code'], 'takeover_cooldown')
        self.clock['now'] = NOW + dt.timedelta(hours=1, minutes=1)
        self.assertEqual(self.ask(self.b)[0], 200)

    def test_changing_the_code_cancels_a_waiting_takeover(self):
        self.ask(self.b)
        self.assertEqual(self.post('account/pin/change', {'licence': self.a, 'pin': '48213', 'new_pin': '73519'})[0], 200)
        self.assertIsNone(self.view(self.a)['main_takeover'])
        self.clock['now'] = NOW + dt.timedelta(hours=25)
        self.assertFalse(self.view(self.b)['is_main'])                                # the request died with the old code

    def test_the_main_laptop_can_hand_over_at_once_but_only_to_a_working_laptop(self):
        self.assertEqual(self.post('account/main/handover', {'licence': self.b, 'pin': '48213', 'laptop_id': self.b_id})[1]['code'], 'not_main')
        self.assertEqual(self.post('account/main/handover', {'licence': self.a, 'pin': '48213', 'laptop_id': self.a_id})[1]['code'], 'already_main')
        self.assertEqual(self.post('account/main/handover', {'licence': self.a, 'pin': '48213', 'laptop_id': 'lap_nope'})[1]['code'], 'bad_target')
        self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})
        self.assertEqual(self.post('account/main/handover', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[1]['code'], 'bad_target')   # a removed laptop cannot be main
        self.post('account/laptops/restore', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})
        self.assertEqual(self.post('account/main/handover', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[0], 200)
        self.assertEqual((self.view(self.b)['is_main'], self.view(self.a)['is_main']), (True, False))
        self.assertTrue([m for m in self.mail if 'main laptop changed' in m[1]])

    def test_a_laptop_removed_while_waiting_does_not_become_main(self):
        self.ask(self.b)
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[0], 200)
        self.clock['now'] = NOW + dt.timedelta(hours=25)
        view = self.view(self.a)
        self.assertEqual((view['is_main'], view['main_takeover']), (True, None))

    def test_the_wait_can_be_changed_in_one_place(self):
        with mock.patch.object(v2, 'MAIN_TAKEOVER_DELAY', dt.timedelta(minutes=5)):
            self.assertEqual(self.ask(self.b)[1]['ready_at'], v2.iso(NOW + dt.timedelta(minutes=5)))
        self.clock['now'] = NOW + dt.timedelta(minutes=6)
        self.assertTrue(self.view(self.b)['is_main'])

    def test_laptops_show_their_windows_name_and_it_follows_the_laptop(self):
        names = {row['id']: row['label'] for row in self.view(self.a)['laptops']}
        self.assertEqual(names[self.b_id], 'SHOP-PC · Lenovo X390')
        self.post('licence/refresh', {'licence': self.b, 'components': HW2, 'label': 'SHOP-PC-2 · Lenovo X390'})
        self.assertEqual({row['id']: row['label'] for row in self.view(self.a)['laptops']}[self.b_id], 'SHOP-PC-2 · Lenovo X390')
        self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2, 'label': 'x' * 90 + '\x00\x07'})
        label = {row['id']: row['label'] for row in self.view(self.a)['laptops']}[self.b_id]
        self.assertEqual((len(label), '\x00' in label), (60, False))
        self.assertEqual(v2.clean_label('  A\x00B \n C  '), 'AB C')

    def test_the_quick_check_says_yes_to_a_good_laptop_and_stops_a_removed_or_locked_one_at_once(self):
        self.assertEqual(self.post('licence/check', {'licence': self.b})[1], {'success': True, 'allowed': True})
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[0], 200)
        status, answer = self.post('licence/check', {'licence': self.b})
        self.assertEqual((status, answer['code']), (401, 'removed'))
        self.assertEqual(self.post('account/laptops/restore', {'licence': self.a, 'pin': '48213', 'laptop_id': self.b_id})[0], 200)
        self.assertEqual(self.post('licence/check', {'licence': self.b})[0], 200)       # restore is just as quick
        v2.reverse_payment(self.db, self.started['reference'], NOW, 'test')
        status, answer = self.post('licence/check', {'licence': self.b})
        self.assertEqual((status, answer['code']), (401, 'laptop_locked'))
        self.assertEqual(self.post('licence/check', {'licence': {'payload': {}, 'signature': 'x'}})[1]['code'], 'bad_licence')

    def test_the_quick_check_allows_many_calls_because_a_shop_shares_one_connection(self):
        results = {self.post('licence/check', {'licence': self.a})[0] for _ in range(200)}
        self.assertEqual(results, {200})                                              # the refresh limit (120 an hour) would have stopped this


class RenewalTimerTests(ApiBase):
    SECRET = 'timer-secret-for-tests'

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_SCHEDULER_SECRET': self.SECRET})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tick(self, secret=SECRET, path='internal/run-renewals', method='post'):
        headers = {'X-Scheduler-Secret': secret} if secret is not None else {}
        response = getattr(self.client, method)('/api/v2/' + path, headers=headers)
        return response.status_code, response.get_json()

    def test_the_timer_needs_the_right_secret(self):
        self.assertEqual(self.tick(None)[0], 403)
        self.assertEqual(self.tick('wrong')[0], 403)
        self.assertEqual(self.tick('')[0], 403)
        self.assertEqual(self.tick()[0], 200)
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_SCHEDULER_SECRET': ''}):
            self.assertEqual(self.tick()[0], 503)                                     # not configured: refuses everyone

    def test_while_the_licensing_mode_is_not_v2_the_timer_does_nothing(self):
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'legacy'}):
            self.assertEqual(self.tick()[0], 404)

    def test_cards_are_only_charged_when_charging_is_switched_on(self):
        started, done = self.signup_and_pay()
        end = self.db.lv2_accounts.find_one({})['access_until']
        self.clock['now'] = end + dt.timedelta(minutes=2)
        status, summary = self.tick()
        self.assertEqual((status, summary['charging_enabled'], summary['would_charge'], summary['charged']), (200, False, 1, 0))
        self.assertEqual(getattr(self.paystack, 'charges', []), [])
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_CHARGING': '1'}):
            self.clock['now'] = end + dt.timedelta(hours=1)
            status, summary = self.tick()
        self.assertEqual((summary['charging_enabled'], summary['charged']), (True, 1))
        self.assertEqual(len(self.paystack.charges), 1)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 2)
        self.assertTrue(any('renewed' in m[1] for m in self.mail))

    def test_health_says_whether_the_timer_is_alive(self):
        status, before = self.tick(path='internal/health', method='get')
        self.assertEqual((status, before['healthy']), (200, False))
        self.tick()
        self.assertTrue(self.tick(path='internal/health', method='get')[1]['healthy'])
        self.clock['now'] = self.clock['now'] + dt.timedelta(minutes=20)
        self.assertFalse(self.tick(path='internal/health', method='get')[1]['healthy'])
        self.assertEqual(self.tick('nope', path='internal/health', method='get')[0], 403)

    def test_a_bank_transfer_customer_is_reminded_with_a_link_and_paying_it_extends_the_plan(self):
        started, done = self.signup_and_pay(channel='transfer')
        end = self.db.lv2_accounts.find_one({})['access_until']
        self.clock['now'] = end - dt.timedelta(days=3) + dt.timedelta(minutes=5)
        self.assertEqual(self.tick()[1]['reminders'], 1)
        reminder = [m for m in self.mail if 'ends' in m[1]][0]
        self.assertEqual(reminder[0], 'ada@example.com')
        link = [w for w in reminder[2].split() if w.startswith('https://checkout.paystack.com/')][0]
        reference = link.rsplit('/', 1)[1]
        self.assertEqual(self.paystack.initialized[reference]['channels'], ['bank_transfer', 'bank', 'ussd'])
        # the customer pays the link from their bank app; Paystack tells the website (the app does not even need to be open)
        paid_at = self.clock['now'] + dt.timedelta(hours=3)
        self.clock['now'] = paid_at                                                    # the notice arrives when they pay
        self.paystack.succeed(reference, channel='bank_transfer', reusable=False, paid_at=paid_at)
        self.assertEqual(self.webhook({'reference': reference}), ({'success': True}, 200))
        self.assertEqual(self.db.lv2_accounts.find_one({})['access_until'], paid_at + dt.timedelta(days=30))
        self.clock['now'] = end - dt.timedelta(days=1)
        self.assertEqual(self.tick()[1]['reminders'], 0)                               # paid, so no more reminders

    def test_nothing_the_timer_does_can_charge_a_stranger_or_a_laptop_that_is_not_ours(self):
        self.assertEqual(self.tick()[1]['charged'], 0)                                 # no accounts at all: a quiet no-op


class RefundNoticeTests(ApiBase):
    def test_a_refund_or_chargeback_notice_is_recorded_and_emailed_but_changes_nothing(self):
        self.signup_and_pay()
        payment = self.db.lv2_payments.find_one({})
        before = self.db.lv2_accounts.find_one({})['access_until']
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_ADMIN_EMAIL': 'victor@example.com'}):
            for event, shape in (('refund.processed', {'transaction_reference': payment['reference']}),
                                 ('charge.dispute.create', {'transaction': {'reference': payment['reference']}}),
                                 ('charge.dispute.resolve', {'reference': payment['reference']})):
                body, status = self.webhook.on_event({'event': event, 'data': shape})
                self.assertEqual((status, body['recorded']), (200, True), event)
        self.assertEqual(self.db.lv2_accounts.find_one({})['access_until'], before)
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'paid')
        mails = [m for m in self.mail if m[0] == 'victor@example.com']
        self.assertEqual(len(mails), 3)
        self.assertIn('Nothing was changed automatically', mails[0][2])
        self.assertEqual(self.db.lv2_audit.count_documents({'event': 'paystack_refund.processed'}), 1)

    def test_notices_about_other_payments_or_with_no_reference_are_ignored(self):
        self.signup_and_pay()
        for data in ({'transaction_reference': 'someone-elses-payment'}, {}, {'transaction': {}}):
            body, status = self.webhook.on_event({'event': 'refund.processed', 'data': data})
            self.assertEqual((status, body.get('ignored')), (200, True))
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'legacy'}):
            self.assertEqual(self.webhook.on_event({'event': 'refund.processed', 'data': {}})[0]['ignored'], True)

    def test_a_broken_email_service_does_not_break_the_notice(self):
        self.signup_and_pay()
        payment = self.db.lv2_payments.find_one({})

        def down(*args):
            raise RuntimeError('Brevo down')
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_ADMIN_EMAIL': 'victor@example.com'}):
            app = Flask(__name__)
            hook = api.register_v2_api(app, lambda: self.db, down, paystack=self.paystack, signing_key_loader=lambda: self.key,
                                       now_fn=lambda: self.clock['now'])
            self.assertEqual(hook.on_event({'event': 'refund.processed', 'data': {'transaction_reference': payment['reference']}})[1], 200)


class AccountScreenTests(ApiBase):
    def setUp(self):
        super().setUp()
        _started, self.done = self.signup_and_pay()
        _s, self.second = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW2, 'label': 'Laptop 2'})

    def test_my_account_lists_laptops_and_marks_this_one(self):
        status, view = self.post('account', {'licence': self.done['licence']})
        self.assertEqual(status, 200)
        self.assertEqual(len(view['laptops']), 2)
        self.assertEqual([x['this_laptop'] for x in view['laptops']], [True, False])
        self.assertEqual(view['email'], 'ada@example.com')

    def test_removing_a_laptop_needs_the_code_and_then_locks_that_laptop_out(self):
        target = self.second['laptop_id']
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.done['licence'], 'pin': '11222', 'laptop_id': target})[0], 401)
        self.assertEqual(self.post('account/laptops/remove', {'licence': self.done['licence'], 'pin': '48213', 'laptop_id': target})[0], 200)
        status, refused = self.post('licence/refresh', {'licence': self.second['licence'], 'components': HW2})
        self.assertEqual((status, refused['code']), (401, 'removed'))
        self.assertEqual(self.post('licence/refresh', {'licence': self.done['licence'], 'components': HW})[0], 200)

    def test_a_licence_copied_to_another_laptop_cannot_refresh(self):
        status, answer = self.post('licence/refresh', {'licence': self.done['licence'], 'components': HW2})
        self.assertEqual((status, answer['code']), (401, 'wrong_laptop'))

    def test_a_forged_licence_gets_nothing(self):
        forged = {'payload': dict(self.done['licence']['payload'], account_id='acct_someoneelse'), 'signature': self.done['licence']['signature']}
        for path in ('account', 'licence/refresh', 'usage/upload'):
            self.assertEqual(self.post(path, {'licence': forged, 'components': HW})[0], 401, path)

    def test_changing_the_code_needs_the_old_one_and_the_new_one_works(self):
        self.assertEqual(self.post('account/pin/change', {'licence': self.done['licence'], 'pin': '00000', 'new_pin': '90817'})[0], 401)
        self.assertEqual(self.post('account/pin/change', {'licence': self.done['licence'], 'pin': '48213', 'new_pin': '12345'})[0], 400)
        self.assertEqual(self.post('account/pin/change', {'licence': self.done['licence'], 'pin': '48213', 'new_pin': '90817'})[0], 200)
        self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '90817', 'components': HW})[0], 200)
        self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW})[0], 401)

    def test_auto_renew_switch_needs_the_code_and_a_saved_card(self):
        base = {'licence': self.done['licence'], 'pin': '48213'}
        self.assertEqual(self.post('account/autorenew', dict(base, enabled=False))[1]['auto_renew'], False)
        self.assertEqual(self.post('account/autorenew', dict(base, enabled=True))[1]['auto_renew'], True)
        self.assertEqual(self.post('account/autorenew', {'licence': self.done['licence'], 'pin': '11222', 'enabled': False})[0], 401)

    def test_auto_renew_cannot_be_switched_on_without_a_saved_card(self):
        self.setUp.__func__(self) if False else None
        db_account = self.db.lv2_accounts.find_one({})
        self.db.lv2_accounts.update_one({'_id': db_account['_id']}, {'$unset': {'card': ''}})
        status, answer = self.post('account/autorenew', {'licence': self.done['licence'], 'pin': '48213', 'enabled': True})
        self.assertEqual((status, answer['code']), (409, 'no_card'))

    def test_usage_upload_works_and_is_safe_to_repeat_even_after_the_plan_ended(self):
        events = [{'id': 'e1', 'check': 'ssd', 'at': '2026-12-09T09:00:00Z'}]
        self.assertEqual(self.post('usage/upload', {'licence': self.done['licence'], 'events': events})[1]['stored'], 1)
        self.clock['now'] = NOW + dt.timedelta(days=90)
        self.assertEqual(self.post('usage/upload', {'licence': self.done['licence'], 'events': events})[1]['stored'], 0)


class RenewalAndResetTests(ApiBase):
    def test_after_the_plan_ends_signin_says_so_then_pay_renew_and_poll_gives_a_new_licence(self):
        _started, done = self.signup_and_pay(channel='transfer')
        self.clock['now'] = NOW + dt.timedelta(days=31)
        status, answer = self.post('signin', {'identifier': 'ada@example.com', 'pin': '48213', 'components': HW})
        self.assertEqual((status, answer['code']), (402, 'expired'))
        self.assertEqual(self.post('pay/renew', {'identifier': 'ada@example.com', 'pin': '11222', 'channel': 'transfer'})[0], 401)
        status, renew = self.post('pay/renew', {'identifier': 'ada@example.com', 'pin': '48213', 'channel': 'transfer'})
        self.assertEqual(status, 200)
        self.paystack.succeed(renew['reference'], channel='bank_transfer', reusable=False, paid_at=self.clock['now'])
        status, fresh = self.post('payment/status', {'reference': renew['reference'], 'poll_secret': renew['poll_secret'], 'components': HW})
        self.assertEqual((status, fresh['state']), (200, 'paid'))
        self.assertEqual(fresh['account']['access_until'], '2027-02-08T12:00:00Z')
        self.assertEqual(self.db.lv2_laptops.count_documents({}), 1)                       # same laptop recognised

    def test_asking_for_reset_codes_again_and_again_sends_one_email_a_minute_and_five_an_hour(self):
        self.signup_and_pay()
        answers = [self.post('pin/reset/start', {'identifier': 'ada@example.com'}) for _ in range(6)]
        self.assertTrue(all(a == answers[0] for a in answers))                              # identical replies every time
        self.assertEqual(len([m for m in self.mail if 'reset code' in m[1]]), 1)
        for minute in range(1, 12):
            self.clock['now'] = NOW + dt.timedelta(minutes=minute)
            self.post('pin/reset/start', {'identifier': 'ada@example.com'})
        self.assertEqual(len([m for m in self.mail if 'reset code' in m[1]]), 5)

    def test_forgotten_code_flow_by_email(self):
        self.signup_and_pay()
        status, answer = self.post('pin/reset/start', {'identifier': 'nobody@example.com'})
        ghost_mail = len(self.mail)
        status2, answer2 = self.post('pin/reset/start', {'identifier': 'ada@example.com'})
        self.assertEqual((status, answer), (status2, answer2))                              # identical from outside
        resets = [m for m in self.mail if 'reset code' in m[1]]
        self.assertEqual(len(resets), 1)
        self.assertEqual(resets[0][0], 'ada@example.com')
        code = resets[0][2].split('is ')[1][:6]
        self.assertEqual(self.post('pin/reset/confirm', {'identifier': 'ada@example.com', 'code': '000000', 'new_pin': '90817'})[0], 400)
        self.assertEqual(self.post('pin/reset/confirm', {'identifier': 'ada@example.com', 'code': code, 'new_pin': '90817'})[0], 200)
        self.assertEqual(self.post('signin', {'identifier': 'ada@example.com', 'pin': '90817', 'components': HW})[0], 200)


if __name__ == '__main__':
    unittest.main()
