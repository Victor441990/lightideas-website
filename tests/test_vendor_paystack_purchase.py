"""Vendor checkout uses in-memory MongoDB and mocked Paystack only."""

import datetime as dt
import hashlib
import hmac
import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mongomock
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from laptopseal_vendor import ensure_vendor_indexes
import laptopseal_vendor_access as vendor_access


SECRET = 'sk_test_synthetic_vendor_secret'
EMAIL = 'buyer@example.test'


class VendorPaystackPurchaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {
            'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only',
            'MONGO_DB_NAME': 'laptopseal_test', 'LAPTOPSEAL_TEST_MODE': '1',
            'LAPTOPSEAL_VENDOR_PAYMENTS_ENABLED': '1',
            'LAPTOPSEAL_PAYMENTS_ENABLED': '0',
            'PAYSTACK_PUBLIC_KEY': 'pk_test_synthetic_vendor_public',
            'PAYSTACK_SECRET_KEY': SECRET,
            'BREVO_API_KEY': 'synthetic-brevo-key',
            'FLASK_SECRET_KEY': 'synthetic-vendor-session',
            'LAPTOPSEAL_LICENSE_PEPPER': 'synthetic-vendor-pepper-long-enough',
            'LAPTOPSEAL_DELIVERY_KEY': Fernet.generate_key().decode(),
            'LAPTOPSEAL_VENDOR_TEST_CODE_CAPTURE': '1',
        })
        cls.env.start()
        cls.mongo = mongomock.MongoClient()
        with patch('pymongo.MongoClient', return_value=cls.mongo):
            cls.backend = importlib.import_module('app')
        cls.brevo_patch = patch.object(cls.backend, 'BREVO_API_KEY', 'synthetic-brevo-key')
        cls.brevo_patch.start()
        cls.mongo_patch = patch.object(cls.backend, '_mongo_client', cls.mongo)
        cls.mongo_patch.start()
        cls.webhook_secret_patch = patch.object(cls.backend, 'PAYSTACK_WEBHOOK_SECRET', SECRET)
        cls.webhook_secret_patch.start()
        cls.backend.app.secret_key = 'synthetic-vendor-session'
        cls.backend.app.config['TESTING'] = True
        cls.db = cls.mongo['laptopseal_test']
        cls.backend.ensure_laptopseal_security_indexes()
        ensure_vendor_indexes(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.webhook_secret_patch.stop()
        cls.mongo_patch.stop()
        cls.brevo_patch.stop()
        cls.env.stop()

    def setUp(self):
        for name in self.db.list_collection_names():
            self.db[name].delete_many({})
        self.client = self.backend.app.test_client()

    def intent(self, plan='single', email=EMAIL, email_confirm=None):
        result = self.client.post('/laptopseal/vendor/initialize_payment',
                                  json={'email': email, 'plan_id': plan,
                                        'email_confirm': email if email_confirm is None
                                        else email_confirm})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(result.json['amount'],
                         self.backend.VENDOR_PLANS[plan]['amount_kobo'])
        return result.json['reference']

    def transaction(self, intent_reference, plan='single', **changes):
        paid = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=2)).isoformat()
        value = {'reference': intent_reference, 'status': 'success', 'currency': 'NGN',
                 'amount': self.backend.VENDOR_PLANS[plan]['amount_kobo'],
                 'paid_at': paid, 'customer': {'email': EMAIL},
                 'metadata': {'product_id': 'laptopseal_vendor', 'plan_id': plan}}
        value.update(changes)
        return value

    def verify(self, reference, transaction):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {'status': True, 'data': transaction}
        with patch.object(self.backend.requests, 'get', return_value=response) as paystack, \
             patch.object(self.backend, 'send_brevo_email') as sender:
            result = self.client.post('/laptopseal/vendor/verify_payment',
                                      json={'reference': reference})
        sender.assert_not_called()
        if result.status_code == 200:
            paystack.assert_called_once()
        return result

    def webhook(self, reference, transaction):
        body = json.dumps({'id': 'event-' + reference, 'event': 'charge.success',
                           'data': {'reference': reference}}).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {'status': True, 'data': transaction}
        with patch.object(self.backend.requests, 'get', return_value=response), \
             patch.object(self.backend, 'send_brevo_email') as sender:
            result = self.client.post('/webhooks/paystack/laptopseal', data=body,
                content_type='application/json', headers={'x-paystack-signature': signature})
        sender.assert_not_called()
        return result

    def test_purchase_issues_one_package_from_verified_paid_time(self):
        ref = self.intent('basic', ' BUYER@EXAMPLE.TEST ')
        paid_at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1))
        transaction = self.transaction(ref, 'basic', paid_at=paid_at.isoformat())
        result = self.verify(ref, transaction)
        self.assertEqual(result.status_code, 200, result.json)
        package = self.db.ls_vendor_packages.find_one({'purchase_reference': ref})
        self.assertEqual((package['plan_id'], package['max_devices'], package['amount_kobo']),
                         ('basic', 5, 800000))
        self.assertEqual(package['expires_at'] - package['issued_at'], dt.timedelta(days=30))
        self.assertEqual(package['issued_at'], paid_at.replace(
            tzinfo=None, microsecond=(paid_at.microsecond // 1000) * 1000))
        self.assertEqual(package['delivery_status'], 'skipped_test')
        self.assertEqual(self.db.ls_vendor_identities.find_one(
            {'_id': package['vendor_id']})['email'], EMAIL)
        self.assertEqual(self.db.ls_payment_intents.find_one({'reference': ref})['state'],
                         'fulfilled')
        self.assertEqual(self.client.get('/laptopseal/vendor/confirmation').status_code, 200)

    def test_each_vendor_offer_uses_its_own_server_price_and_capacity(self):
        for plan, amount, capacity in (('single', 200000, 1), ('basic', 800000, 5),
                                       ('business', 3000000, 20),
                                       ('unlimited', 6000000, 200)):
            with self.subTest(plan=plan):
                reference = self.intent(plan)
                self.assertEqual(self.verify(reference, self.transaction(
                    reference, plan)).status_code, 200)
                package = self.db.ls_vendor_packages.find_one(
                    {'purchase_reference': reference})
                self.assertEqual((package['amount_kobo'], package['max_devices']),
                                 (amount, capacity))
        self.assertEqual(self.db.ls_vendor_packages.count_documents({}), 4)

    def test_duplicate_callback_webhook_and_interrupted_intent_repair(self):
        ref = self.intent()
        transaction = self.transaction(ref)
        self.assertEqual(self.verify(ref, transaction).status_code, 200)
        with patch.object(self.backend.requests, 'get') as paystack:
            repeat = self.client.post('/laptopseal/vendor/verify_payment',
                                      json={'reference': ref})
        self.assertTrue(repeat.json['already_fulfilled'])
        paystack.assert_not_called()
        self.assertEqual(self.webhook(ref, transaction).status_code, 200)
        self.assertEqual(self.webhook(ref, transaction).status_code, 200)
        self.assertEqual(self.db.ls_vendor_packages.count_documents({'purchase_reference': ref}), 1)
        self.assertEqual(self.db.ls_paystack_events.count_documents({}), 1)
        self.db.ls_payment_intents.update_one({'reference': ref},
                                              {'$set': {'state': 'pending'}})
        repaired = self.verify(ref, transaction)
        self.assertTrue(repaired.json['already_fulfilled'])
        self.assertEqual(self.db.ls_payment_intents.find_one({'reference': ref})['state'],
                         'fulfilled')
        self.assertEqual(self.db.ls_vendor_packages.count_documents({'purchase_reference': ref}), 1)

    def test_signed_webhook_can_fulfill_without_browser_callback(self):
        ref = self.intent()
        transaction = self.transaction(ref)
        self.assertEqual(self.webhook(ref, transaction).status_code, 200)
        self.assertEqual(self.db.ls_vendor_packages.count_documents({'purchase_reference': ref}), 1)
        repeat = self.client.post('/laptopseal/vendor/verify_payment', json={'reference': ref})
        self.assertTrue(repeat.json['already_fulfilled'])

    def test_invalid_payment_details_issue_no_package(self):
        for change in ({'status': 'failed'}, {'currency': 'USD'},
                       {'amount': 199999}, {'customer': {'email': 'other@example.test'}},
                       {'metadata': {'product_id': 'laptopseal', 'plan_id': 'single'}},
                       {'reference': 'other-reference-0001'}, {'paid_at': None}):
            with self.subTest(change=change):
                ref = self.intent()
                result = self.verify(ref, self.transaction(ref, **change))
                self.assertEqual(result.status_code, 400)
        self.assertEqual(self.db.ls_vendor_packages.count_documents({}), 0)

    def test_multiple_purchases_remain_separate_and_portal_is_email_bound(self):
        first = self.intent('single')
        self.assertEqual(self.verify(first, self.transaction(first)).status_code, 200)
        second = self.intent('business')
        self.assertEqual(self.verify(second, self.transaction(second, 'business')).status_code, 200)
        self.assertEqual(self.db.ls_vendor_packages.count_documents({}), 2)
        self.assertEqual(self.client.get('/api/laptopseal/vendor/packages').status_code, 401)
        captured = []
        with patch('laptopseal_vendor_api.Path.write_text',
                   side_effect=lambda content, **kwargs: captured.append(content)), \
             patch('laptopseal_vendor_api.os.chmod'):
            requested = self.client.post('/api/laptopseal/vendor/auth/request',
                                         json={'email': EMAIL})
        self.assertEqual(requested.status_code, 202)
        code = captured[-1].splitlines()[1]
        verified = self.client.post('/api/laptopseal/vendor/auth/verify',
                                    json={'email': EMAIL, 'code': code})
        self.assertEqual(verified.status_code, 200)
        listing = self.client.get('/api/laptopseal/vendor/packages')
        self.assertEqual({p['plan_id'] for p in listing.json['packages']},
                         {'single', 'business'})

    def test_checkout_gate_test_keys_indexes_and_webhook_signature(self):
        with patch.dict(os.environ, {'LAPTOPSEAL_VENDOR_PAYMENTS_ENABLED': '0'}):
            page = self.client.get('/laptopseal/vendor/purchase')
            self.assertEqual(page.status_code, 200)
            self.assertIn(b'Vendor checkout is currently disabled', page.data)
            self.assertNotIn(b'js.paystack.co', page.data)
            self.assertEqual(self.client.post('/laptopseal/vendor/initialize_payment',
                             json={'email': EMAIL, 'email_confirm': EMAIL, 'plan_id': 'single'}).status_code, 403)
        enabled_page = self.client.get('/laptopseal/vendor/purchase')
        self.assertIn(b'js.paystack.co', enabled_page.data)
        self.assertIn(b'60,000', enabled_page.data)
        selected = self.client.get('/laptopseal/vendor/purchase?plan=business')
        self.assertIn(b'value="business" selected', selected.data)
        invalid = self.client.get('/laptopseal/vendor/purchase?plan=unknown')
        self.assertIn(b'value="single" selected', invalid.data)
        self.assertEqual(self.client.post('/laptopseal/vendor/initialize_payment',
            json={'email': EMAIL, 'email_confirm': EMAIL, 'plan_id': 'single'},
            headers={'Origin': 'https://unrelated.example.test'}).status_code, 403)
        with patch.dict(os.environ, {'PAYSTACK_SECRET_KEY': 'sk_live_wrong'}):
            self.assertEqual(self.client.post('/laptopseal/vendor/initialize_payment',
                             json={'email': EMAIL, 'email_confirm': EMAIL, 'plan_id': 'single'}).status_code, 503)
        self.db.ls_vendor_packages.drop_index('vendor_purchase_unique')
        self.assertEqual(self.client.post('/laptopseal/vendor/initialize_payment',
                         json={'email': EMAIL, 'email_confirm': EMAIL, 'plan_id': 'single'}).status_code, 503)
        ensure_vendor_indexes(self.db)
        ref = self.intent()
        with patch.object(self.backend.requests, 'get') as paystack:
            bad = self.client.post('/webhooks/paystack/laptopseal',
                data=json.dumps({'event': 'charge.success', 'data': {'reference': ref}}),
                content_type='application/json', headers={'x-paystack-signature': 'invalid'})
        self.assertEqual(bad.status_code, 401)
        paystack.assert_not_called()
        self.assertEqual(self.db.ls_vendor_packages.count_documents({}), 0)

    def keyed(self, package):
        # Give a hand-made package a real key, exactly as the checkout does.
        package.update(vendor_access.new_key_fields(vendor_access.cipher_from_env()))
        return package, vendor_access.reveal_key(package, vendor_access.cipher_from_env())

    def test_production_email_notice_carries_the_activation_key(self):
        package, key = self.keyed({'plan_id': 'business', 'max_devices': 20,
                   'amount_kobo': 3000000, 'issued_at': dt.datetime(2026, 11, 21),
                   'expires_at': dt.datetime(2027, 1, 1),
                   'purchase_reference': 'LSV_synthetic_reference_123'})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.assertTrue(self.backend._send_vendor_package_email(package, EMAIL))
        sender.assert_called_once()
        self.assertIn('laptopseal/vendor', sender.call_args.args[2])
        self.assertIn('20 laptops', sender.call_args.args[3])
        self.assertIn('₦30,000', sender.call_args.args[3])
        self.assertIn('21 November 2026', sender.call_args.args[3])
        self.assertIn('Scan the laptop QR code', sender.call_args.args[3])      # more laptops, for now
        self.assertIn('YOUR ACTIVATION KEY', sender.call_args.args[3])
        self.assertIn(key, sender.call_args.args[3])
        self.assertIn(key, sender.call_args.args[2])
        self.assertIn('Enter License Key', sender.call_args.args[3])
        self.assertTrue(vendor_access.looks_like_key(key))

    def test_email_without_a_readable_key_is_not_sent(self):
        package = {'plan_id': 'single', 'max_devices': 1, 'amount_kobo': 200000,
                   'issued_at': dt.datetime(2026, 12, 2), 'expires_at': dt.datetime(2027, 1, 1),
                   'purchase_reference': 'LSV_synthetic_reference_123'}   # no key on it
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.assertFalse(self.backend._send_vendor_package_email(package, EMAIL))
        sender.assert_not_called()

    def test_confirmation_email_failure_preserves_issued_package(self):
        reference = self.intent()
        intent = self.db.ls_payment_intents.find_one({'reference': reference})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=False) as sender:
            outcome = self.backend._fulfill_verified_vendor_payment(
                intent, self.transaction(reference))
        self.assertTrue(outcome['success'])
        sender.assert_called_once()
        package = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        self.assertEqual(package['delivery_status'], 'pending')
        self.assertEqual(self.db.ls_vendor_packages.count_documents(
            {'purchase_reference': reference}), 1)

    def test_failed_email_retry_sends_same_notice_once(self):
        reference = self.intent()
        intent = self.db.ls_payment_intents.find_one({'reference': reference})
        transaction = self.transaction(reference)
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', side_effect=[False, True]) as sender, \
             patch.object(self.backend.requests, 'get') as paystack, \
             patch.object(self.backend, '_vendor_payment_configuration_error', return_value=None):
            self.backend._fulfill_verified_vendor_payment(intent, transaction)
            self.assertEqual(self.db.ls_vendor_packages.find_one(
                {'purchase_reference': reference})['delivery_status'], 'pending')
            repeat = self.client.post('/laptopseal/vendor/verify_payment',
                                      json={'reference': reference})
            self.assertEqual(repeat.status_code, 200, repeat.json)
            self.assertTrue(repeat.json['already_fulfilled'])
            repeat = self.client.post('/laptopseal/vendor/verify_payment',
                                      json={'reference': reference})
            self.assertEqual(repeat.status_code, 200, repeat.json)
            self.assertTrue(repeat.json['already_fulfilled'])
        paystack.assert_not_called()
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(self.db.ls_vendor_packages.find_one(
            {'purchase_reference': reference})['delivery_status'], 'sent')
        self.assertEqual(self.db.ls_vendor_packages.count_documents(
            {'purchase_reference': reference}), 1)

    # --- confirm-email: the address is typed twice and must match ---

    def post_intent(self, **body):
        return self.client.post('/laptopseal/vendor/initialize_payment', json=body)

    def test_mismatched_confirmation_email_is_refused_and_creates_nothing(self):
        result = self.post_intent(email=EMAIL, email_confirm='buyer@example.tset', plan_id='single')
        self.assertEqual(result.status_code, 400)
        self.assertIn('do not match', result.json['error'])
        self.assertEqual(self.db.ls_payment_intents.count_documents({}), 0)

    def test_missing_or_blank_confirmation_email_is_refused(self):
        for body in ({'email': EMAIL, 'plan_id': 'single'},
                     {'email': EMAIL, 'email_confirm': '', 'plan_id': 'single'},
                     {'email': EMAIL, 'email_confirm': None, 'plan_id': 'single'},
                     {'email': EMAIL, 'email_confirm': 12345, 'plan_id': 'single'}):
            self.assertEqual(self.post_intent(**body).status_code, 400, body)
        self.assertEqual(self.db.ls_payment_intents.count_documents({}), 0)

    def test_confirmation_ignores_case_and_surrounding_spaces_like_the_main_field(self):
        result = self.post_intent(email='  Buyer@Example.TEST ', email_confirm='buyer@example.test',
                                  plan_id='basic')
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(self.db.ls_payment_intents.find_one({})['email'], EMAIL)

    def test_purchase_page_shows_a_confirm_email_box_and_the_script_checks_it(self):
        page = self.client.get('/laptopseal/vendor/purchase').get_data(as_text=True)
        self.assertIn('id="purchase-email-confirm"', page)
        self.assertIn('Confirm email address', page)
        self.assertIn('v2-confirm-email', page)           # new script version, so browsers re-fetch it
        script = (Path(__file__).resolve().parents[1] / 'static' / 'js' /
                  'laptopseal-vendor-purchase.js').read_text(encoding='utf-8')
        self.assertIn("getElementById('purchase-email-confirm')", script)
        self.assertIn('email_confirm: emailConfirm', script)
        self.assertLess(script.index('do not match'), script.index('initialize_payment'))

    # --- activation key: issued with the package, shown, emailed, and usable in the desktop app ---

    HARDWARE_A, HARDWARE_B = 'a1' * 16, 'b2' * 16

    def paid_package(self, plan='basic', client=None):
        reference = self.intent(plan)
        self.assertEqual(self.verify(reference, self.transaction(reference, plan)).status_code, 200)
        return self.db.ls_vendor_packages.find_one({'purchase_reference': reference})

    def key_of(self, package):
        return vendor_access.reveal_key(package, vendor_access.cipher_from_env())

    def activate(self, key, hardware):
        with patch.object(self.backend, 'VENDOR_TRANSACTION_RUNNER', lambda callback: callback(None)):
            return self.client.post('/laptopseal/activate_key', json={'key': key, 'hardware_id': hardware})

    def license_check(self, key, hardware):
        return self.client.post('/laptopseal/check_license',
                                json={'token': key, 'hardware_id': hardware}).json

    def test_every_new_package_gets_its_own_key_stored_only_as_a_hash_and_encrypted_copy(self):
        first, second = self.paid_package('single'), self.paid_package('basic')
        keys = [self.key_of(first), self.key_of(second)]
        self.assertTrue(all(vendor_access.looks_like_key(key) for key in keys))
        self.assertNotEqual(keys[0], keys[1])
        everything = ''.join(repr(list(self.db[name].find())) for name in self.db.list_collection_names())
        for key in keys:
            self.assertNotIn(key, everything)
            self.assertNotIn(vendor_access.canonical_key(key), everything)
        self.assertIn('vendor_key_unique', self.db.ls_vendor_packages.index_information())

    def test_confirmation_page_shows_the_key_with_a_copy_button_only_after_payment(self):
        reference = self.intent()
        before = self.client.get('/laptopseal/vendor/confirmation').get_data(as_text=True)
        self.assertNotIn('activation-key', before)
        self.assertEqual(self.verify(reference, self.transaction(reference)).status_code, 200)
        package = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        page = self.client.get('/laptopseal/vendor/confirmation').get_data(as_text=True)
        self.assertIn(self.key_of(package), page)
        self.assertIn('data-copy="activation-key"', page)
        self.assertIn('Enter License Key', page)
        self.assertIn('laptopseal-copy.js', page)
        stranger = self.backend.app.test_client().get('/laptopseal/vendor/confirmation')
        self.assertEqual(stranger.status_code, 302)                  # another browser never sees it
        self.assertNotIn(self.key_of(package), stranger.get_data(as_text=True))

    def test_the_key_activates_the_first_laptop_the_way_the_desktop_app_calls_it(self):
        package = self.paid_package('basic')
        key = self.key_of(package)
        done = self.activate(key, self.HARDWARE_A)
        self.assertEqual(done.status_code, 200, done.json)
        self.assertTrue(done.json['success'])
        self.assertEqual((done.json['tier'], done.json['devices_used'], done.json['max_devices']),
                         ('basic', 1, 5))
        status = self.license_check(key, self.HARDWARE_A)
        self.assertTrue(status['valid'])
        self.assertIn(status['days_left'], (29, 30))
        self.assertTrue(status['expires_at_utc'].endswith('+00:00'))
        again = self.activate(key.lower().replace('-', ''), self.HARDWARE_A)   # typed sloppily, same laptop
        self.assertTrue(again.json['success'])
        self.assertEqual(again.json['devices_used'], 1)

    def test_a_second_laptop_cannot_use_the_same_key_and_is_told_why(self):
        package = self.paid_package('basic')
        key = self.key_of(package)
        self.assertTrue(self.activate(key, self.HARDWARE_A).json['success'])
        refused = self.activate(key, self.HARDWARE_B)
        self.assertFalse(refused.json['success'])
        self.assertIn('already tied to another laptop', refused.json['error'])
        self.assertIn('link', refused.json['error'])
        self.assertFalse(self.license_check(key, self.HARDWARE_B)['valid'])
        self.assertTrue(self.license_check(key, self.HARDWARE_A)['valid'])

    def test_unknown_keys_and_other_text_are_refused_without_leaking_anything(self):
        unknown = self.activate(vendor_access.generate_key(), self.HARDWARE_A)
        self.assertFalse(unknown.json['success'])
        self.assertIn('Activation could not be completed', unknown.json['error'])
        other = self.activate('this-is-not-a-key-at-all-1234567', self.HARDWARE_A)   # older owner/customer path
        self.assertFalse(other.json['success'])
        self.assertEqual(self.license_check(vendor_access.generate_key(), self.HARDWARE_A),
                         {'valid': False, 'tier': 'free'})

    def test_key_attempts_are_rate_limited_per_laptop(self):
        statuses = [self.activate(vendor_access.generate_key(), self.HARDWARE_A).status_code
                    for _ in range(14)]
        self.assertEqual(statuses[:12], [200] * 12)
        self.assertEqual(statuses[12:], [429, 429])

    def test_checkout_refuses_to_take_money_when_a_key_could_not_be_delivered(self):
        with patch.dict(os.environ, {'LAPTOPSEAL_DELIVERY_KEY': ''}):
            result = self.post_intent(email=EMAIL, email_confirm=EMAIL, plan_id='single')
            self.assertEqual(result.status_code, 503)
            self.assertIn('Secure activation delivery', result.json['error'])
            self.assertEqual(self.db.ls_payment_intents.count_documents({}), 0)
            page = self.client.get('/laptopseal/vendor/purchase').get_data(as_text=True)
            self.assertIn('Vendor checkout is currently disabled', page)

    def test_the_email_for_a_real_purchase_carries_the_same_key_shown_on_screen(self):
        reference = self.intent('business')
        intent = self.db.ls_payment_intents.find_one({'reference': reference})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender, \
             patch.object(self.backend, '_vendor_payment_configuration_error', return_value=None):
            outcome = self.backend._fulfill_verified_vendor_payment(
                intent, self.transaction(reference, 'business'))
        self.assertTrue(outcome['success'])
        package = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        key = self.key_of(package)
        sender.assert_called_once()
        self.assertIn(key, sender.call_args.args[3])
        self.assertIn(key, sender.call_args.args[2])
        self.assertEqual(package['delivery_status'], 'sent')
        page = self.client.get('/laptopseal/vendor/confirmation').get_data(as_text=True)
        self.assertIn(key, page)

    def test_a_package_that_predates_keys_receives_one_when_fulfilment_runs_again(self):
        reference = self.intent('single')
        intent = self.db.ls_payment_intents.find_one({'reference': reference})
        transaction = self.transaction(reference, 'single')
        self.assertTrue(self.backend._fulfill_verified_vendor_payment(intent, transaction)['success'])
        self.db.ls_vendor_packages.update_one(
            {'purchase_reference': reference},
            {'$unset': {'key_hash': '', 'key_encrypted': '', 'key_device_hash': '', 'key_bound_at': ''}})
        self.assertTrue(self.backend._fulfill_verified_vendor_payment(intent, transaction)['success'])
        package = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        self.assertTrue(vendor_access.looks_like_key(self.key_of(package)))
        first_key = self.key_of(package)
        self.assertTrue(self.backend._fulfill_verified_vendor_payment(intent, transaction)['success'])
        self.assertEqual(self.key_of(self.db.ls_vendor_packages.find_one(
            {'purchase_reference': reference})), first_key)             # never replaced

    # --- installer link: the website's own /laptopseal/download route (phones get a notice) ---

    SITE_DOWNLOAD = 'https://lightideastechnology.com.ng/laptopseal/download'
    DESKTOP = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    PHONE = {'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile'}

    def _email_for_package(self):
        package, _ = self.keyed({'plan_id': 'single', 'max_devices': 1, 'amount_kobo': 200000,
                   'issued_at': dt.datetime(2026, 12, 2), 'expires_at': dt.datetime(2027, 1, 1),
                   'purchase_reference': 'LSV_synthetic_reference_123'})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}),              patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.assertTrue(self.backend._send_vendor_package_email(package, EMAIL))
        return sender.call_args.args[2], sender.call_args.args[3]   # html, text

    def test_email_links_to_the_website_download_route_not_the_github_file(self):
        html, text = self._email_for_package()
        self.assertIn(self.SITE_DOWNLOAD, text)
        self.assertIn('href="' + self.SITE_DOWNLOAD + '"', html)
        self.assertNotIn('github.com', text)
        self.assertNotIn('github.com', html)
        live = self.client.get('/laptopseal/version.json').json
        self.assertIn('version ' + live['version'], text)
        self.assertIn('unknown publisher', text)
        self.assertIn('YOUR ACTIVATION KEY', text)

    def test_the_linked_route_sends_desktops_to_the_installer_and_phones_to_a_notice(self):
        desktop = self.client.get('/laptopseal/download', headers=self.DESKTOP)
        self.assertEqual(desktop.status_code, 302)
        self.assertEqual(desktop.headers['Location'],
                         self.client.get('/laptopseal/version.json').json['url'])
        phone = self.client.get('/laptopseal/download', headers=self.PHONE)
        self.assertEqual(phone.status_code, 200)            # notice page, no file
        self.assertNotIn('Location', phone.headers)
        # One source of truth: change the setting and the route (and so the link) follows.
        with patch.object(self.backend, 'LAPTOPSEAL_SETUP_URL', 'https://example.test/new.exe'),              patch.object(self.backend, 'LAPTOPSEAL_LATEST_VERSION', '9.9.9'):
            self.assertEqual(self.client.get('/laptopseal/download',
                                             headers=self.DESKTOP).headers['Location'],
                             'https://example.test/new.exe')
            self.assertIn('version 9.9.9', self._email_for_package()[1])
            self.assertIn(self.SITE_DOWNLOAD, self._email_for_package()[1])

    def test_confirmation_page_links_to_the_download_route_only_after_payment_is_confirmed(self):
        reference = self.intent()
        page = self.client.get('/laptopseal/vendor/confirmation')   # intent exists, no package yet
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'Payment not yet confirmed', page.data)
        self.assertNotIn(b'Download LaptopSeal', page.data)
        self.assertEqual(self.verify(reference, self.transaction(reference)).status_code, 200)
        page = self.client.get('/laptopseal/vendor/confirmation')
        self.assertIn(b'Payment confirmed', page.data)
        self.assertIn(b'Download LaptopSeal for Windows', page.data)
        self.assertIn(b'href="/laptopseal/download"', page.data)
        self.assertNotIn(b'github.com', page.data)
        self.assertIn(b'unknown publisher', page.data)
        with patch.object(self.backend, 'LAPTOPSEAL_LATEST_VERSION', '9.9.9'):
            page = self.client.get('/laptopseal/vendor/confirmation')
        self.assertIn(b'version 9.9.9', page.data)


if __name__ == '__main__':
    unittest.main()
