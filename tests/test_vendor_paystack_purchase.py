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
from werkzeug.security import generate_password_hash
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
        # The resend email is sent in the background in production; most tests want to look at the result
        # straight away, so they run it inline. The timing tests below switch this off on purpose.
        inline = patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', lambda job: job())
        inline.start()
        self.addCleanup(inline.stop)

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
        package.update(vendor_access.new_access_fields(vendor_access.cipher_from_env()))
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
        self.assertIn('20 laptops', sender.call_args.args[3])
        self.assertIn('₦30,000', sender.call_args.args[3])
        self.assertIn('21 November 2026', sender.call_args.args[3])
        self.assertIn('Activate with QR Code', sender.call_args.args[3])         # the link's instructions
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

    def test_after_the_30_days_the_same_laptop_and_the_same_key_are_refused_by_the_real_endpoints(self):
        package = self.paid_package('basic')                      # a real purchase through the checkout code
        key = self.key_of(package)
        expires_at = self.db.ls_vendor_packages.find_one({'_id': package['_id']})['expires_at']
        # Day 0: the laptop activates normally.
        self.assertTrue(self.activate(key, self.HARDWARE_A).json['success'])
        self.assertTrue(self.license_check(key, self.HARDWARE_A)['valid'])

        real_now = vendor_access.utcnow

        def days_later(days):                                     # move the website's clock forward
            return patch.object(vendor_access, 'utcnow',
                                lambda: real_now() + dt.timedelta(days=days))

        # Day 29, still inside the window: the same laptop is fine, and typing the key again is free.
        with days_later(29):
            self.assertTrue(self.license_check(key, self.HARDWARE_A)['valid'])
            retyped = self.activate(key, self.HARDWARE_A)
            self.assertTrue(retyped.json['success'])
            self.assertEqual(retyped.json['devices_used'], 1)

        # Once the 30 days have passed, BOTH things the desktop app does are refused.
        for days in (30, 31, 90):
            with days_later(days):
                status = self.license_check(key, self.HARDWARE_A)          # what runs every time the app starts
                self.assertFalse(status['valid'], days)
                self.assertEqual(status['error'], 'License expired', days)
                for typed in (key, key.lower().replace('-', ' ')):          # the person types the key in again
                    refused = self.activate(typed, self.HARDWARE_A)
                    self.assertFalse(refused.json['success'], days)
                    self.assertEqual(refused.json['error'], 'This key has expired.', days)

        after = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertEqual(after['expires_at'], expires_at)                   # refusing did not extend anything
        self.assertEqual(after['allocated_count'], 1)                       # and did not use or free a slot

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

    # --- activation link: shown, emailed, opened, and re-sent (the SAME key and link) ---

    SITE = 'https://lightideastechnology.com.ng'

    def link_of(self, package):
        return vendor_access.reveal_link_token(package, vendor_access.cipher_from_env())

    def go_live(self, package):
        """Make a test-mode package behave like a production one so the real email code runs."""
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'environment': 'production'}})
        return self.db.ls_vendor_packages.find_one({'_id': package['_id']})

    def resend(self, email, **kwargs):
        return self.client.post('/api/laptopseal/vendor/resend', json={'email': email}, **kwargs)

    def test_the_confirmation_page_shows_the_link_with_a_copy_button(self):
        package = self.paid_package('basic')
        token = self.link_of(package)
        page = self.client.get('/laptopseal/vendor/confirmation').get_data(as_text=True)
        self.assertIn('/laptopseal/vendor/link#t=' + token, page)
        self.assertIn('data-copy="activation-link"', page)
        self.assertIn('Copy link', page)
        self.assertIn('Activate with QR Code', page)
        self.assertNotIn('?t=', page)                                  # never a query string
        self.assertNotIn('vendor portal', page.lower())
        self.assertNotIn('sign-in code', page.lower())

    def test_a_one_laptop_package_still_shows_the_link_with_a_note(self):
        self.paid_package('single')
        page = self.client.get('/laptopseal/vendor/confirmation').get_data(as_text=True)
        self.assertIn('/laptopseal/vendor/link#t=', page)
        self.assertIn('covers one laptop, so you only need the key', page)

    def test_the_link_page_is_plain_and_carries_no_token(self):
        package = self.paid_package('basic')
        response = self.client.get('/laptopseal/vendor/link')
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertIn('laptopseal-vendor-link.js', page)
        self.assertIn('id="continue"', page)
        self.assertNotIn(self.link_of(package), page)
        # Asking for the page with a token in the fragment or in the query string changes nothing.
        with_query = self.client.get('/laptopseal/vendor/link?t=' + self.link_of(package))
        self.assertEqual(with_query.get_data(as_text=True), page)
        self.assertEqual(self.db.ls_vendor_sessions.count_documents({}), 0)    # opening it opened nothing

    def test_the_email_has_the_key_and_the_link_and_no_sign_in_code_step(self):
        package = self.paid_package('basic')
        package = self.go_live(package)
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.assertTrue(self.backend._send_vendor_package_email(package, EMAIL))
        subject, html, text = sender.call_args.args[1:4]
        key, token = self.key_of(package), self.link_of(package)
        link = self.SITE + '/laptopseal/vendor/link#t=' + token
        self.assertEqual(subject, 'Your LaptopSeal activation key and link')
        for body in (html, text):
            self.assertIn(key, body)
            self.assertIn(link, body)
        self.assertIn('href="' + link + '"', html)
        for old in ('sign-in code', 'Verify your email', 'verification code', 'one-time code'):
            self.assertNotIn(old.lower(), text.lower(), old)
        self.assertIn('Enter License Key', text)
        self.assertIn('Activate with QR Code', text)
        self.assertIn('do not share them', text)

    def test_the_email_is_not_sent_if_either_the_key_or_the_link_is_missing(self):
        package = self.go_live(self.paid_package('basic'))
        for field in ('link_encrypted', 'key_encrypted'):
            broken = {k: v for k, v in package.items() if k != field}
            with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
                 patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
                self.assertFalse(self.backend._send_vendor_package_email(broken, EMAIL), field)
            sender.assert_not_called()

    def test_resend_sends_the_same_key_and_the_same_link_and_changes_nothing(self):
        package = self.go_live(self.paid_package('basic'))
        before = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            answer = self.resend(' ' + EMAIL.upper() + ' ')
        self.assertEqual(answer.status_code, 202)
        sender.assert_called_once()
        self.assertEqual(sender.call_args.args[0], EMAIL)
        self.assertEqual(sender.call_args.args[1], 'Your LaptopSeal activation key and link (sent again)')
        self.assertIn(self.key_of(package), sender.call_args.args[3])
        self.assertIn(self.link_of(package), sender.call_args.args[3])
        after = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        for field in ('key_hash', 'key_encrypted', 'link_hash', 'link_encrypted', 'issued_at',
                      'expires_at', 'allocated_count', 'key_device_hash'):
            self.assertEqual(after[field], before[field], field)          # nothing new, window unchanged

    def test_resend_answers_exactly_the_same_for_known_unknown_and_throttled_addresses(self):
        package = self.go_live(self.paid_package('basic'))
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            known = self.resend(EMAIL)
            throttled = self.resend(EMAIL)                                # inside the 60 second pause
            unknown = self.resend('nobody@example.test')
        for answer in (known, throttled, unknown):
            self.assertEqual(answer.status_code, 202)
        self.assertEqual(known.get_data(), throttled.get_data())
        self.assertEqual(known.get_data(), unknown.get_data())
        self.assertEqual(list(known.json), ['message'])
        sender.assert_called_once()                                       # only the first, known request mailed
        self.assertIsNone(self.db.ls_vendor_identities.find_one({'email': 'nobody@example.test'}))

    def test_resend_rejects_bad_requests_without_revealing_anything(self):
        self.go_live(self.paid_package('basic'))
        self.assertEqual(self.resend('not-an-email').status_code, 400)
        self.assertEqual(self.resend('').status_code, 400)
        self.assertEqual(self.client.post('/api/laptopseal/vendor/resend', data='email=' + EMAIL).status_code, 403)
        self.assertEqual(self.resend(EMAIL, headers={'Origin': 'https://evil.example.test'}).status_code, 403)
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.resend(EMAIL, headers={'Sec-Fetch-Site': 'cross-site'})
        sender.assert_not_called()

    def test_resend_covers_each_active_package_but_not_expired_revoked_or_other_peoples(self):
        first = self.go_live(self.paid_package('single'))
        second = self.go_live(self.paid_package('basic'))
        expired = self.go_live(self.paid_package('business'))
        revoked = self.go_live(self.paid_package('unlimited'))
        self.db.ls_vendor_packages.update_one({'_id': expired['_id']}, {'$set': {
            'expires_at': dt.datetime.utcnow() - dt.timedelta(days=1)}})
        self.db.ls_vendor_packages.update_one({'_id': revoked['_id']}, {'$set': {'status': 'revoked'}})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.resend(EMAIL)
        bodies = [call.args[3] for call in sender.call_args_list]
        self.assertEqual(len(bodies), 2)
        sent_keys = {self.key_of(first), self.key_of(second)}
        self.assertEqual({k for k in sent_keys if any(k in b for b in bodies)}, sent_keys)
        for left_out in (expired, revoked):
            self.assertFalse(any(self.key_of(left_out) in b for b in bodies))

    def test_resend_never_mixes_in_a_test_package_on_the_real_site(self):
        self.paid_package('basic')                                   # still environment "test"
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.assertEqual(self.resend(EMAIL).status_code, 202)
        sender.assert_not_called()

    def test_resend_gives_an_older_package_its_key_and_link_once(self):
        package = self.go_live(self.paid_package('basic'))
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$unset': {
            'key_hash': '', 'key_encrypted': '', 'link_hash': '', 'link_encrypted': ''}})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as sender:
            self.resend(EMAIL)
        made = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertTrue(vendor_access.looks_like_key(self.key_of(made)))
        self.assertIn(self.key_of(made), sender.call_args.args[3])
        self.assertIn(self.link_of(made), sender.call_args.args[3])

    def test_a_failed_send_leaves_everything_alone_and_looks_the_same_to_the_caller(self):
        package = self.go_live(self.paid_package('basic'))
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', side_effect=RuntimeError('mail down')):
            answer = self.resend(EMAIL)
        self.assertEqual(answer.status_code, 202)
        self.assertEqual(list(answer.json), ['message'])

    # --- owner-only: look up packages and unbind a laptop ---

    # --- "Already paid? Resend my access" answers in the same time whether or not the address has a package ---

    def wait_until(self, condition, timeout=10):
        import time as _time
        end = _time.monotonic() + timeout
        while _time.monotonic() < end:
            if condition():
                return True
            _time.sleep(0.02)
        self.fail('condition never became true')

    def slow_mail(self, seconds):
        """A fake email service that takes `seconds` to answer."""
        import threading as _threading
        import time as _time
        sent, lock = [], _threading.Lock()

        def slow(*args, **kwargs):
            _time.sleep(seconds)
            with lock:
                sent.append(args)
            return True
        return sent, slow

    def real_background(self):
        """Use the real background worker and real email settings for this test only."""
        return (patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', None),
                patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}))

    def test_the_resend_reply_does_not_wait_for_the_email_to_be_sent(self):
        import time as _time
        package = self.go_live(self.paid_package('basic'))
        sent, slow = self.slow_mail(0.8)
        runner, env = self.real_background()
        with runner, env, patch.object(self.backend, 'send_brevo_email', side_effect=slow):
            started = _time.monotonic()
            answer = self.resend(EMAIL)
            took = _time.monotonic() - started
            self.assertEqual(answer.status_code, 202)
            self.assertLess(took, 0.4, took)                          # the mail call alone takes 0.8 s
            self.wait_until(lambda: len(sent) == 1)                   # ...and it still goes out afterwards
            self.wait_until(lambda: 'access_emailed_at' in self.db.ls_vendor_packages.find_one({'_id': package['_id']}))
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']})['access_email_count'], 1)

    def test_known_and_unknown_addresses_get_their_reply_in_the_same_time(self):
        import statistics
        import time as _time
        self.go_live(self.paid_package('basic'))
        sent, slow = self.slow_mail(0.5)
        known, unknown = [], []
        runner, env = self.real_background()
        with runner, env, patch.object(self.backend, 'send_brevo_email', side_effect=slow):
            for number in range(4):
                self.db.ls_vendor_auth_counters.delete_many({})       # skip the 60 second pause
                started = _time.monotonic()
                self.resend(EMAIL)
                known.append(_time.monotonic() - started)
                self.db.ls_vendor_auth_counters.delete_many({})
                started = _time.monotonic()
                self.resend('nobody%d@example.test' % number)
                unknown.append(_time.monotonic() - started)
            self.wait_until(lambda: len(sent) == 4)                    # every real request did send its email
        self.assertLess(max(known), 0.3, known)
        self.assertLess(max(unknown), 0.3, unknown)
        self.assertLess(abs(statistics.median(known) - statistics.median(unknown)), 0.1, (known, unknown))

    def test_every_active_package_still_gets_its_email_in_the_background(self):
        first = self.go_live(self.paid_package('basic'))
        second = self.go_live(self.paid_package('single'))
        sent, slow = self.slow_mail(0.2)
        runner, env = self.real_background()
        with runner, env, patch.object(self.backend, 'send_brevo_email', side_effect=slow):
            self.assertEqual(self.resend(EMAIL).status_code, 202)
            self.wait_until(lambda: len(sent) == 2)
            for package in (first, second):
                self.wait_until(lambda p=package: 'access_emailed_at' in self.db.ls_vendor_packages.find_one({'_id': p['_id']}))

    def test_a_failure_in_the_background_never_reaches_the_caller_and_later_requests_still_work(self):
        package = self.go_live(self.paid_package('basic'))
        runner, env = self.real_background()
        with runner, env, patch.object(self.backend, 'send_brevo_email', side_effect=[RuntimeError('mail down'), True]) as mail:
            self.assertEqual(self.resend(EMAIL).status_code, 202)
            self.wait_until(lambda: mail.call_count == 1)
            self.assertNotIn('access_emailed_at', self.db.ls_vendor_packages.find_one({'_id': package['_id']}))
            self.db.ls_vendor_auth_counters.delete_many({})
            self.assertEqual(self.resend(EMAIL).status_code, 202)     # the worker survived the failure
            self.wait_until(lambda: 'access_emailed_at' in self.db.ls_vendor_packages.find_one({'_id': package['_id']}))

    def test_an_unexpected_error_inside_the_background_job_is_logged_without_the_address_and_never_escapes(self):
        # (A failing mail service is handled lower down and just means "not sent". This is a different layer:
        # something unexpected in the lookup itself, which must be recorded for the owner and nothing more.)
        package = self.go_live(self.paid_package('basic'))
        runner, env = self.real_background()
        with runner, env, self.assertLogs(self.backend.app.logger, level='WARNING') as logged,                 patch.object(self.backend.vendor_access, 'ensure_access', side_effect=RuntimeError('database hiccup')):
            self.assertEqual(self.resend(EMAIL).status_code, 202)
            self.wait_until(lambda: len(logged.records) >= 1)
        self.assertIn('vendor resend job failed', logged.output[0])
        self.assertNotIn(EMAIL, ' '.join(logged.output))
        sent, slow = self.slow_mail(0.05)
        self.db.ls_vendor_auth_counters.delete_many({})
        with runner, env, patch.object(self.backend, 'send_brevo_email', side_effect=slow):
            self.assertEqual(self.resend(EMAIL).status_code, 202)       # the worker is still alive afterwards
            self.wait_until(lambda: 'access_emailed_at' in self.db.ls_vendor_packages.find_one({'_id': package['_id']}))

    def test_the_reply_itself_reads_no_packages_and_sends_nothing(self):
        # The identity lookup, the package lookup and the email all belong to the background job:
        # until it runs, a real address and an unknown one have caused exactly the same work.
        package = self.go_live(self.paid_package('basic'))
        before = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        captured = []
        with patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', captured.append), \
             patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True) as mail, \
             patch.object(self.backend.vendor_access, 'ensure_access') as ensure:
            import mongomock.collection as mc
            touched = []
            real_find_one, real_find = mc.Collection.find_one, mc.Collection.find

            def spy_one(collection, *args, **kwargs):
                touched.append(collection.name)
                return real_find_one(collection, *args, **kwargs)

            def spy_find(collection, *args, **kwargs):
                touched.append(collection.name)
                return real_find(collection, *args, **kwargs)
            with patch.object(mc.Collection, 'find_one', spy_one), patch.object(mc.Collection, 'find', spy_find):
                self.resend(EMAIL)
                self.db.ls_vendor_auth_counters.delete_many({})
                self.resend('nobody@example.test')
            self.assertEqual(len(captured), 2)                         # one job each, nothing more
            self.assertEqual((mail.call_count, ensure.call_count), (0, 0))
            self.assertNotIn('ls_vendor_identities', touched)          # the buyer lookup is not part of the reply
            self.assertNotIn('ls_vendor_packages', touched)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']}), before)

    def test_the_background_job_uses_the_site_mode_seen_when_the_request_arrived(self):
        package = self.go_live(self.paid_package('basic'))              # a production package
        captured = []
        with patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', captured.append), \
             patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}):
            self.resend(EMAIL)                                         # arrived on the real site
        with patch.object(self.backend.vendor_access, 'ensure_access', wraps=self.backend.vendor_access.ensure_access) as ensure:
            captured[0]()                                              # runs later, when test mode happens to be '1'
        self.assertEqual(ensure.call_count, 1)                         # it still looked at production packages
        self.assertEqual(ensure.call_args.args[1]['_id'], package['_id'])

    def test_the_background_worker_runs_at_most_four_jobs_at_once_and_loses_none(self):
        import threading as _threading
        import time as _time
        lock, state, finished = _threading.Lock(), {'running': 0, 'peak': 0}, []

        def job():
            with lock:
                state['running'] += 1
                state['peak'] = max(state['peak'], state['running'])
            _time.sleep(0.15)
            with lock:
                state['running'] -= 1
                finished.append(1)
        with patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', None):
            for _ in range(12):
                self.backend._run_in_background(job)
            self.wait_until(lambda: len(finished) == 12)
        self.assertLessEqual(state['peak'], 4)
        self.assertGreaterEqual(state['peak'], 2)                      # it really is concurrent

    def test_throttled_and_bad_requests_behave_as_before_with_the_background_worker(self):
        self.go_live(self.paid_package('basic'))
        captured = []
        with patch.object(self.backend, 'VENDOR_BACKGROUND_RUNNER', captured.append):
            first = self.resend(EMAIL)
            throttled = self.resend(EMAIL)                              # inside the 60 second pause
            bad = self.resend('not-an-email')
        self.assertEqual((first.status_code, throttled.status_code, bad.status_code), (202, 202, 400))
        self.assertEqual(first.json, throttled.json)                    # the same neutral answer
        self.assertEqual(len(captured), 1)                              # only the first one did any work

    ADMIN_CSRF = 'synthetic-admin-csrf'

    def as_admin(self):
        with self.client.session_transaction() as session:
            session['admin_logged_in'] = True
            session['csrf_token'] = self.ADMIN_CSRF

    def admin_password(self):
        return patch.object(self.backend, 'ADMIN_PASSWORD_HASH',
                            generate_password_hash('synthetic-admin-password'))

    def unbind(self, package_id, allocation_id, password='synthetic-admin-password', csrf=True):
        headers = {'X-CSRF-Token': self.ADMIN_CSRF} if csrf else {}
        with patch.object(self.backend, 'VENDOR_TRANSACTION_RUNNER', lambda callback: callback(None)):
            return self.client.post('/api/laptopseal/vendor-packages/unbind', headers=headers, json={
                'package_id': package_id, 'allocation_id': allocation_id, 'admin_password': password})

    def test_the_owner_tools_need_the_admin_login_and_customers_cannot_reach_them(self):
        package = self.paid_package('basic')
        self.assertTrue(self.activate(self.key_of(package), self.HARDWARE_A).json['success'])
        allocation = self.db.ls_vendor_allocations.find_one({'package_id': package['_id']})
        self.assertEqual(self.client.get('/api/laptopseal/vendor-packages?q=' + EMAIL).status_code, 401)
        self.assertEqual(self.unbind(package['_id'], allocation['_id']).status_code, 401)
        # Holding the buyer's own link session or key gives no admin access either.
        token = self.link_of(package)
        self.client.post('/api/laptopseal/vendor/link/exchange', json={'token': token})
        self.assertEqual(self.client.get('/api/laptopseal/vendor-packages?q=' + EMAIL).status_code, 401)
        self.assertEqual(self.unbind(package['_id'], allocation['_id']).status_code, 401)
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({}), 1)

    def test_unbind_also_needs_the_security_token_and_the_admin_password_again(self):
        package = self.paid_package('basic')
        self.activate(self.key_of(package), self.HARDWARE_A)
        allocation = self.db.ls_vendor_allocations.find_one({'package_id': package['_id']})
        self.as_admin()
        with self.admin_password():
            self.assertEqual(self.unbind(package['_id'], allocation['_id'], csrf=False).status_code, 400)
            self.assertEqual(self.unbind(package['_id'], allocation['_id'], password='wrong').status_code, 403)
            self.assertEqual(self.unbind(package['_id'], allocation['_id'], password='').status_code, 403)
            cross = self.client.post('/api/laptopseal/vendor-packages/unbind',
                                     headers={'X-CSRF-Token': self.ADMIN_CSRF, 'Sec-Fetch-Site': 'cross-site'},
                                     json={'package_id': package['_id'], 'allocation_id': allocation['_id'],
                                           'admin_password': 'synthetic-admin-password'})
            self.assertEqual(cross.status_code, 403)
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({}), 1)    # nothing was removed

    def test_the_lookup_finds_by_email_reference_or_id_and_shows_no_secrets(self):
        package = self.paid_package('basic')
        key = self.key_of(package)
        token = self.link_of(package)
        self.activate(key, self.HARDWARE_A)
        self.as_admin()
        by_email = self.client.get('/api/laptopseal/vendor-packages?q=' + EMAIL.upper() + '%20')
        by_reference = self.client.get('/api/laptopseal/vendor-packages?q=' + package['purchase_reference'])
        by_id = self.client.get('/api/laptopseal/vendor-packages?q=' + package['_id'])
        for found in (by_email, by_reference, by_id):
            self.assertEqual(found.status_code, 200)
            self.assertEqual([p['id'] for p in found.json['packages']], [package['_id']])
            self.assertEqual(found.headers['Cache-Control'], 'no-store')
            text = found.get_data(as_text=True)
            for secret in (key, vendor_access.canonical_key(key), token, package['key_hash'],
                           package['link_hash'], package['key_encrypted'], package['link_encrypted']):
                self.assertNotIn(secret, text)
        shown = by_email.json['packages'][0]
        self.assertEqual((shown['email'], shown['plan_id'], shown['allocated_count'], shown['max_devices']),
                         (EMAIL, 'basic', 1, 5))
        self.assertEqual(len(shown['allocations'][0]['device_hint']), 10)
        self.assertEqual(shown['allocations'][0]['via'], 'key')
        self.assertTrue(shown['has_key'] and shown['has_link'])
        for nothing in ('', 'unknown@example.test', 'LSV_not_a_reference'):
            self.assertEqual(self.client.get('/api/laptopseal/vendor-packages?q=' + nothing).json,
                             {'packages': []})

    def test_unbinding_a_laptop_switches_it_off_frees_its_slot_and_lets_a_replacement_use_the_key(self):
        package = self.paid_package('basic')
        key = self.key_of(package)
        self.assertTrue(self.activate(key, self.HARDWARE_A).json['success'])
        self.assertTrue(self.license_check(key, self.HARDWARE_A)['valid'])
        self.assertFalse(self.activate(key, self.HARDWARE_B).json['success'])        # tied to laptop A
        allocation = self.db.ls_vendor_allocations.find_one({'package_id': package['_id']})
        self.as_admin()
        with self.admin_password():
            done = self.unbind(package['_id'], allocation['_id'])
        self.assertEqual(done.status_code, 200, done.json)
        self.assertTrue(done.json['success'])
        self.assertTrue(done.json['key_released'])
        self.assertEqual(done.json['remaining_slots'], 5)
        self.assertFalse(self.license_check(key, self.HARDWARE_A)['valid'])            # old laptop is off
        replacement = self.activate(key, self.HARDWARE_B)
        self.assertTrue(replacement.json['success'])
        self.assertEqual(replacement.json['devices_used'], 1)
        self.assertEqual(self.db.ls_license_audit.count_documents({'event': 'vendor_device_unbound'}), 1)
        entry = self.db.ls_license_audit.find_one({'event': 'vendor_device_unbound'})
        self.assertNotIn('synthetic-admin-password', repr(entry))
        self.assertNotIn(key, repr(entry))

    def test_unbinding_something_that_does_not_exist_is_a_clear_not_found(self):
        package = self.paid_package('basic')
        self.as_admin()
        with self.admin_password():
            self.assertEqual(self.unbind(package['_id'], 'no-such-slot').status_code, 404)
            self.assertEqual(self.unbind('no-such-package', 'no-such-slot').status_code, 404)

    def test_the_admin_page_has_the_panel_and_only_ever_uses_text_not_html(self):
        self.as_admin()
        page = self.client.get('/victor-admin/laptopseal').get_data(as_text=True)
        self.assertIn('Vendor Packages: unbind a laptop', page)
        self.assertIn("/api/laptopseal/vendor-packages/unbind", page)
        self.assertIn("'X-CSRF-Token': adminCsrfToken", page)
        block = page[page.index('function vpSay'):page.index('async function revokeOwnerKey')]
        self.assertNotIn('innerHTML', block)                    # customer data is shown as text only

    # --- owner-only: make a new key and/or link ---

    def renew(self, package_id, password='synthetic-admin-password', csrf=True, **body):
        headers = {'X-CSRF-Token': self.ADMIN_CSRF} if csrf else {}
        payload = {'package_id': package_id, 'admin_password': password}
        payload.update(body)
        with patch.object(self.backend, 'VENDOR_TRANSACTION_RUNNER', lambda callback: callback(None)):
            return self.client.post('/api/laptopseal/vendor-packages/regenerate', headers=headers, json=payload)

    def test_making_new_access_needs_the_admin_login_the_security_token_and_the_password_again(self):
        package = self.paid_package('basic')
        before = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertEqual(self.renew(package['_id'], key=True).status_code, 401)               # not logged in
        token = self.link_of(package)
        self.client.post('/api/laptopseal/vendor/link/exchange', json={'token': token})       # a buyer's own session
        self.assertEqual(self.renew(package['_id'], key=True, link=True).status_code, 401)
        self.as_admin()
        with self.admin_password():
            self.assertEqual(self.renew(package['_id'], csrf=False, key=True).status_code, 400)
            self.assertEqual(self.renew(package['_id'], password='wrong', key=True).status_code, 403)
            self.assertEqual(self.renew(package['_id'], password='', key=True).status_code, 403)
            cross = self.client.post('/api/laptopseal/vendor-packages/regenerate',
                                     headers={'X-CSRF-Token': self.ADMIN_CSRF, 'Sec-Fetch-Site': 'cross-site'},
                                     json={'package_id': package['_id'], 'key': True,
                                           'admin_password': 'synthetic-admin-password'})
            self.assertEqual(cross.status_code, 403)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']}), before)    # nothing changed

    def test_the_route_checks_the_admin_login_itself_not_only_through_the_shared_guard(self):
        # Two independent layers: the shared before-request guard AND the route's own check. Switch the
        # shared guard off for this one request and a logged-out caller must STILL be refused.
        package = self.paid_package('basic')
        before = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        with patch.object(self.backend, 'ADMIN_WRITE_ENDPOINTS', set()):
            reply = self.client.post('/api/laptopseal/vendor-packages/regenerate', headers={'X-CSRF-Token': self.ADMIN_CSRF},
                                     json={'package_id': package['_id'], 'key': True, 'admin_password': 'synthetic-admin-password'})
        self.assertEqual(reply.status_code, 401)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']}), before)

    def test_it_must_be_told_clearly_what_to_renew(self):
        package = self.paid_package('basic')
        self.as_admin()
        with self.admin_password():
            for body in ({}, {'key': False, 'link': False}, {'key': 'true'}, {'link': 1}, {'key': None}):
                self.assertEqual(self.renew(package['_id'], **body).status_code, 400, body)
            self.assertEqual(self.renew('', key=True).status_code, 400)
            self.assertEqual(self.renew(None, key=True).status_code, 400)
            self.assertEqual(self.renew(['x'], key=True).status_code, 400)
        self.assertEqual(self.db.ls_license_audit.count_documents({'event': 'vendor_access_regenerated'}), 0)

    def test_a_new_key_switches_off_the_old_one_and_the_new_one_works(self):
        package = self.paid_package('basic')
        old_key = self.key_of(package)
        self.assertTrue(self.activate(old_key, self.HARDWARE_A).json['success'])
        self.assertTrue(self.license_check(old_key, self.HARDWARE_A)['valid'])
        self.as_admin()
        with self.admin_password():
            done = self.renew(package['_id'], key=True)
        self.assertEqual(done.status_code, 200, done.json)
        self.assertEqual((done.json['success'], done.json['key'], done.json['link'], done.json['emailed']),
                         (True, True, False, False))
        new_key = self.key_of(self.db.ls_vendor_packages.find_one({'_id': package['_id']}))
        self.assertNotEqual(new_key, old_key)
        self.assertFalse(self.license_check(old_key, self.HARDWARE_A)['valid'])               # the leaked key is dead
        self.assertFalse(self.activate(old_key, self.HARDWARE_B).json['success'])
        self.assertTrue(self.activate(new_key, self.HARDWARE_A).json['success'])               # the owner of the laptop re-enters it
        self.assertTrue(self.license_check(new_key, self.HARDWARE_A)['valid'])
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']})['allocated_count'], 1)
        entry = self.db.ls_license_audit.find_one({'event': 'vendor_access_regenerated'})
        for secret in (old_key, new_key, 'synthetic-admin-password'):
            self.assertNotIn(secret, repr(entry))

    def test_a_new_link_kills_the_old_link_and_any_phone_sign_in_it_made(self):
        package = self.paid_package('basic')
        old_token = self.link_of(package)
        phone = self.backend.app.test_client()
        self.assertEqual(phone.post('/api/laptopseal/vendor/link/exchange', json={'token': old_token}).status_code, 200)
        self.assertEqual(phone.get('/api/laptopseal/vendor/session').status_code, 200)         # signed in with the old link
        self.as_admin()
        with self.admin_password():
            done = self.renew(package['_id'], link=True)
        self.assertEqual(done.status_code, 200, done.json)
        self.assertEqual((done.json['link'], done.json['key'], done.json['sessions_revoked']), (True, False, 1))
        self.assertEqual(phone.get('/api/laptopseal/vendor/session').status_code, 401)         # that sign-in is over
        stranger = self.backend.app.test_client()
        self.assertEqual(stranger.post('/api/laptopseal/vendor/link/exchange', json={'token': old_token}).status_code, 404)
        new_token = self.link_of(self.db.ls_vendor_packages.find_one({'_id': package['_id']}))
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(stranger.post('/api/laptopseal/vendor/link/exchange', json={'token': new_token}).status_code, 200)
        key = self.key_of(package)
        self.assertTrue(self.activate(key, self.HARDWARE_A).json['success'])                   # the key was not touched

    def test_the_response_never_contains_the_new_key_or_link_or_any_hash(self):
        package = self.paid_package('basic')
        self.as_admin()
        with self.admin_password():
            done = self.renew(package['_id'], key=True, link=True)
        fresh = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        text = done.get_data(as_text=True)
        for secret in (self.key_of(fresh), vendor_access.canonical_key(self.key_of(fresh)), self.link_of(fresh),
                       fresh['key_hash'], fresh['link_hash'], fresh['key_encrypted'], fresh['link_encrypted'],
                       self.key_of(package), self.link_of(package)):
            self.assertNotIn(secret, text)
        self.assertEqual(set(done.json), {'success', 'key', 'link', 'sessions_revoked', 'emailed'})

    def test_emailing_the_buyer_sends_the_NEW_access_only_when_asked_and_only_to_the_buyer(self):
        package = self.paid_package('basic')
        old_key = self.key_of(package)
        self.as_admin()
        with self.admin_password(), patch.object(self.backend, '_send_vendor_package_email', return_value=True) as send:
            quiet = self.renew(package['_id'], key=True)                                        # not asked: no email
            self.assertEqual((quiet.json['emailed'], send.call_count), (False, 0))
            loud = self.renew(package['_id'], key=True, link=True, send_email=True)
        self.assertEqual((loud.status_code, loud.json['emailed']), (200, True))
        self.assertEqual(send.call_count, 1)
        sent_package, sent_to = send.call_args.args
        self.assertEqual(sent_to, EMAIL)
        self.assertEqual(send.call_args.kwargs, {'resent': True})
        fresh = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertEqual(self.key_of(sent_package), self.key_of(fresh))                         # the email carries the new key
        self.assertNotEqual(self.key_of(sent_package), old_key)
        self.assertEqual(fresh['access_email_count'], 1)                                        # and is recorded as sent
        for truthy in ('yes', 1, 'true'):
            with self.admin_password(), patch.object(self.backend, '_send_vendor_package_email', return_value=True) as again:
                self.renew(package['_id'], key=True, send_email=truthy)
            self.assertEqual(again.call_count, 0, truthy)                                       # only a real true counts

    def test_a_failed_email_does_not_undo_the_renewal_and_says_so(self):
        package = self.paid_package('basic')
        self.as_admin()
        with self.admin_password(), patch.object(self.backend, '_send_vendor_package_email', side_effect=RuntimeError('mail down')):
            done = self.renew(package['_id'], key=True, send_email=True)
        self.assertEqual((done.status_code, done.json['success'], done.json['emailed']), (200, True, False))
        fresh = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertNotEqual(self.key_of(fresh), self.key_of(package))                           # the renewal stood
        self.assertNotIn('access_emailed_at', fresh)

    def test_expired_revoked_and_unknown_packages_are_refused_and_nothing_changes(self):
        expired, revoked = self.paid_package('single'), self.paid_package('single')
        self.db.ls_vendor_packages.update_one({'_id': expired['_id']}, {'$set': {
            'expires_at': dt.datetime.utcnow() - dt.timedelta(days=1)}})
        self.db.ls_vendor_packages.update_one({'_id': revoked['_id']}, {'$set': {'status': 'revoked'}})
        snapshot = {p['_id']: p for p in self.db.ls_vendor_packages.find({})}
        self.as_admin()
        with self.admin_password():
            self.assertEqual(self.renew(expired['_id'], key=True).status_code, 409)
            self.assertEqual(self.renew(revoked['_id'], link=True).status_code, 409)
            self.assertEqual(self.renew('no-such-package', key=True).status_code, 404)
        self.assertEqual({p['_id']: p for p in self.db.ls_vendor_packages.find({})}, snapshot)

    def test_it_refuses_politely_when_secure_delivery_is_not_configured(self):
        package = self.paid_package('basic')
        before = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.as_admin()
        with self.admin_password(), patch.dict(os.environ, {'LAPTOPSEAL_DELIVERY_KEY': ''}):
            self.assertEqual(self.renew(package['_id'], key=True).status_code, 503)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']}), before)

    def test_after_renewing_the_overview_says_the_buyer_has_not_been_sent_the_new_access(self):
        package = self.go_live(self.paid_package('basic'))
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {
            'access_emailed_at': dt.datetime.utcnow(), 'access_email_count': 2, 'delivery_status': 'sent'}})
        self.as_admin()
        row = self.client.get('/api/laptopseal/vendor-packages/overview').json['packages'][0]
        self.assertEqual(row['email_code'], 'sent')
        with self.admin_password():
            self.assertEqual(self.renew(package['_id'], key=True).status_code, 200)
        row = self.client.get('/api/laptopseal/vendor-packages/overview').json['packages'][0]
        self.assertEqual((row['email_code'], row['email_label']), ('not_emailed', 'Created, not emailed yet'))

    def test_the_admin_page_has_the_renew_buttons_with_a_plain_warning_and_shows_text_only(self):
        self.as_admin()
        page = self.client.get('/victor-admin/laptopseal').get_data(as_text=True)
        for text in ('New key', 'New link', 'New key + link', 'Also email the buyer the new access',
                     '/api/laptopseal/vendor-packages/regenerate', 'The OLD KEY stops working at once',
                     'The OLD LINK stops working at once', 'use Unbind for any laptop you do not recognise'):
            self.assertIn(text, page)
        block = page[page.index('function renderRegenerateRow'):page.index('let vendorOverview')]
        self.assertNotIn('innerHTML', block)

    # --- owner-only overview of every vendor package ---

    def overview_json(self):
        response = self.client.get('/api/laptopseal/vendor-packages/overview')
        self.assertEqual(response.status_code, 200)
        return response.json, response

    def test_the_overview_is_for_the_owner_only(self):
        package = self.paid_package('basic')
        self.assertEqual(self.client.get('/api/laptopseal/vendor-packages/overview').status_code, 401)
        # Neither the buyer's own link session nor holding the key gives access to it.
        self.client.post('/api/laptopseal/vendor/link/exchange', json={'token': self.link_of(package)})
        self.assertEqual(self.client.get('/api/laptopseal/vendor-packages/overview').status_code, 401)
        self.assertEqual(self.backend.app.test_client().get(
            '/api/laptopseal/vendor-packages/overview').status_code, 401)
        self.as_admin()
        data, response = self.overview_json()
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(len(data['packages']), 1)

    def test_a_real_purchase_appears_with_buyer_plan_slots_status_and_key_link_state(self):
        package = self.paid_package('basic')
        self.as_admin()
        data, response = self.overview_json()
        row = data['packages'][0]
        self.assertEqual((row['email'], row['plan_id'], row['price_naira']), (EMAIL, 'basic', 8000))
        self.assertEqual((row['allocated_count'], row['max_devices'], row['state']), (0, 5, 'active'))
        self.assertEqual((row['key'], row['link'], row['link_opened']), ('unused', 'created', 0))
        self.assertEqual(row['email_code'], 'test_mode')            # this fixture runs in test mode: no email
        self.assertEqual(data['summary']['test'], 1)
        text = response.get_data(as_text=True)
        for secret in (self.key_of(package), self.link_of(package), package['key_hash'], package['link_hash'],
                       package['key_encrypted'], package['link_encrypted']):
            self.assertNotIn(secret, text)

    def test_the_row_changes_as_the_key_is_used_and_the_link_is_opened(self):
        package = self.paid_package('basic')
        self.as_admin()
        self.assertTrue(self.activate(self.key_of(package), self.HARDWARE_A).json['success'])
        self.client.post('/api/laptopseal/vendor/link/exchange', json={'token': self.link_of(package)})
        self.client.post('/api/laptopseal/vendor/link/exchange', json={'token': self.link_of(package)})
        self.as_admin()                                              # the exchange replaced the session cookie
        row = self.overview_json()[0]['packages'][0]
        self.assertEqual((row['allocated_count'], row['key'], row['link_opened']), (1, 'tied', 2))

    def test_an_expired_package_shows_as_expired_and_not_in_the_active_totals(self):
        package = self.paid_package('single')
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {
            'expires_at': dt.datetime.utcnow() - dt.timedelta(days=1)}})
        self.as_admin()
        data, _ = self.overview_json()
        self.assertEqual(data['packages'][0]['state'], 'expired')
        self.assertEqual((data['summary']['active'], data['summary']['expired']), (0, 1))
        self.assertEqual(data['summary']['slots_total'], 0)

    def test_the_email_sent_moment_is_recorded_only_when_a_send_really_succeeds(self):
        reference = self.intent('basic')
        intent = self.db.ls_payment_intents.find_one({'reference': reference})
        transaction = self.transaction(reference, 'basic')
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, '_vendor_payment_configuration_error', return_value=None), \
             patch.object(self.backend, 'send_brevo_email', return_value=False):
            self.assertTrue(self.backend._fulfill_verified_vendor_payment(intent, transaction)['success'])
        failed = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        self.assertNotIn('access_emailed_at', failed)                # the send failed: nothing is claimed
        self.assertEqual(failed['delivery_status'], 'pending')
        self.as_admin()
        self.assertEqual(self.overview_json()[0]['packages'][0]['email_code'], 'pending')
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, '_vendor_payment_configuration_error', return_value=None), \
             patch.object(self.backend, 'send_brevo_email', return_value=True):
            self.assertTrue(self.backend._fulfill_verified_vendor_payment(intent, transaction)['success'])
        sent = self.db.ls_vendor_packages.find_one({'purchase_reference': reference})
        self.assertEqual(sent['access_email_count'], 1)
        self.assertIsNotNone(sent['access_emailed_at'])
        row = self.overview_json()[0]['packages'][0]
        self.assertEqual((row['email_code'], row['email_label']), ('sent', 'Sent 1x'))

    def test_a_resend_adds_to_the_count_and_a_failed_resend_does_not(self):
        package = self.go_live(self.paid_package('basic'))
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True):
            self.resend(EMAIL)
        once = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.assertEqual(once['access_email_count'], 1)
        self.db.ls_vendor_auth_counters.delete_many({})              # skip the 60 second pause
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', side_effect=RuntimeError('mail down')):
            self.resend(EMAIL)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']})['access_email_count'], 1)
        self.db.ls_vendor_auth_counters.delete_many({})
        with patch.dict(os.environ, {'LAPTOPSEAL_TEST_MODE': '0'}), \
             patch.object(self.backend, 'send_brevo_email', return_value=True):
            self.resend(EMAIL)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']})['access_email_count'], 2)
        self.as_admin()
        self.assertEqual(self.overview_json()[0]['packages'][0]['email_label'], 'Sent 2x')

    def test_the_admin_page_has_the_section_and_the_dashboard_links_to_it(self):
        self.as_admin()
        page = self.client.get('/victor-admin/laptopseal').get_data(as_text=True)
        for text in ('id="vendor-packages"', 'Vendor Packages: every purchase', 'Laptops used',
                     'Key + link email', 'Keys not used yet', '/api/laptopseal/vendor-packages/overview',
                     'Live purchases only'):
            self.assertIn(text, page)
        block = page[page.index('let vendorOverview'):page.index('async function revokeOwnerKey')]
        self.assertNotIn('innerHTML', block)                         # buyer details are shown as text only
        dashboard = (Path(__file__).resolve().parents[1] / 'templates' / 'admin_dashboard.html').read_text(encoding='utf-8')
        self.assertIn("/victor-admin/laptopseal#vendor-packages", dashboard)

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
