"""LaptopSeal 2.0 licensing core: accounts, code security, payments, licences, laptops, usage."""
import datetime as dt
import os
import unittest
from unittest import mock

import mongomock
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', 'test-pepper-for-unit-tests-only')
import laptopseal_v2 as v2  # noqa: E402

v2.PIN_ITERATIONS = 1000        # tests only: the real setting is slow on purpose

NOW = dt.datetime(2026, 12, 9, 12, 0, 0)
HW_A = {'system_uuid': 'AAAA-1111-UUID', 'board_serial': 'BOARD-SERIAL-9', 'disk_serial': 'DISK-SERIAL-77',
        'cpu_id': 'BFEBFBFF000906EA', 'install_id': 'install-aaaaaaaaaaaaaaaa'}
HW_B = {'system_uuid': 'BBBB-2222-UUID', 'board_serial': 'BOARD-OTHER-1', 'disk_serial': 'DISK-OTHER-5',
        'cpu_id': 'BFEBFBFF000A0000', 'install_id': 'install-bbbbbbbbbbbbbbbb'}


def tx(reference, account, paid_at=NOW, amount=v2.PRICE_KOBO, channel='card', reusable=True, status='success',
       product='laptopseal_v2', email=None):
    return {'status': status, 'reference': reference, 'amount': amount, 'currency': 'NGN', 'channel': channel,
            'paid_at': paid_at.isoformat() + 'Z', 'metadata': {'product': product, 'account_id': account['_id']},
            'customer': {'email': email or account['email']},
            'authorization': {'authorization_code': 'AUTH_abc123', 'reusable': reusable, 'last4': '4081', 'brand': 'visa'}}


class Base(unittest.TestCase):
    def setUp(self):
        # The test database deletes 'expired' entries using the REAL clock. These tests live on a fixed pretend date,
        # so freeze that clock too, or they would start failing every day.
        freeze = mock.patch('mongomock.utcnow', return_value=NOW)
        freeze.start()
        self.addCleanup(freeze.stop)
        self.db = mongomock.MongoClient()['lv2_test']
        v2.ensure_indexes(self.db)
        self.key = Ed25519PrivateKey.generate()
        self.card_key = Fernet.generate_key().decode()
        patcher = mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_CARD_KEY': self.card_key})
        patcher.start()
        self.addCleanup(patcher.stop)

    def paid_account(self, email='ada@example.com', phone='08031234567', pin='48213', paid_at=NOW, **tx_args):
        account = v2.create_pending_account(self.db, 'Ada Obi', email, phone, pin, paid_at)
        ref = 'ref-' + account['_id']
        v2.record_payment(self.db, account, tx(ref, account, paid_at, **tx_args), 'signup', paid_at)
        return self.db.lv2_accounts.find_one({'_id': account['_id']})


class DetailsTests(unittest.TestCase):
    def test_phone_formats_collapse_to_one_number(self):
        for text in ('08031234567', '+234 803 123 4567', '2348031234567', '803-123-4567'):
            self.assertEqual(v2.normalise_phone(text), '2348031234567', text)
        self.assertIsNone(v2.normalise_phone('12345'))
        self.assertIsNone(v2.normalise_phone('abc'))

    def test_email_is_lowercased_and_checked(self):
        self.assertEqual(v2.normalise_email('  Ada@Example.COM '), 'ada@example.com')
        self.assertIsNone(v2.normalise_email('not-an-email'))

    def test_code_must_be_five_digits_and_not_obvious(self):
        self.assertIsNone(v2.pin_problem('48213'))
        for bad in ('1234', '123456', 'abcde', '12 45', '', None, '12345', '00000', '77777', '54321'):
            self.assertIsNotNone(v2.pin_problem(bad), bad)

    def test_code_hashing_is_cheap_enough_that_attackers_cannot_jam_the_website_with_it(self):
        # The lockouts protect the 5-digit code. A slow hash would only let an attacker keep the website's workers busy.
        self.assertLessEqual(v2.PIN_ITERATIONS_DEFAULT, 60_000)
        self.assertGreaterEqual(v2.PIN_ITERATIONS_DEFAULT, 10_000)
        import hashlib
        import time
        started = time.perf_counter()
        for _ in range(5):
            hashlib.pbkdf2_hmac('sha256', b'x', b'y' * 16, v2.PIN_ITERATIONS_DEFAULT)
        self.assertLess((time.perf_counter() - started) / 5, 0.25)

    def test_old_hashes_made_with_a_different_cost_still_check_correctly(self):
        old_cost = v2.PIN_ITERATIONS
        try:
            v2.PIN_ITERATIONS = 200_000
            stored = v2.hash_pin('48213')
            v2.PIN_ITERATIONS = 1000
            self.assertTrue(v2.check_pin(stored, '48213'))
            self.assertFalse(v2.check_pin(stored, '48214'))
        finally:
            v2.PIN_ITERATIONS = old_cost

    def test_code_is_stored_hashed_and_checks_correctly(self):
        stored = v2.hash_pin('48213')
        self.assertNotIn('48213', stored)
        self.assertTrue(v2.check_pin(stored, '48213'))
        self.assertFalse(v2.check_pin(stored, '48214'))
        self.assertNotEqual(v2.hash_pin('48213'), stored)       # fresh salt every time
        self.assertFalse(v2.check_pin('garbage', '48213'))


class SignupProtectionTests(Base):
    """A half-finished sign-up must not be deleted by someone else, and a payment must never be lost."""
    D1, D2 = 'device-one-0123456789', 'device-two-0123456789'

    def test_another_device_cannot_take_over_a_sign_up_that_is_still_open(self):
        v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW, self.D1)
        with self.assertRaises(v2.V2Error) as caught:
            v2.create_pending_account(self.db, 'Not Ada', 'ada@example.com', '08099999999', '90817', NOW + dt.timedelta(minutes=5), self.D2)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'signup_in_progress'))
        with self.assertRaises(v2.V2Error):                                         # also by phone number
            v2.create_pending_account(self.db, 'Not Ada', 'other@example.com', '08031234567', '90817', NOW + dt.timedelta(minutes=5), self.D2)
        still = self.db.lv2_accounts.find_one({'email': 'ada@example.com'})
        self.assertEqual(still['name'], 'Ada')
        self.assertTrue(v2.check_pin(still['pin_hash'], '48213'))                    # nobody changed her code

    def test_the_same_device_can_start_again_and_a_forgotten_sign_up_can_be_replaced_after_30_minutes(self):
        v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW, self.D1)
        again = v2.create_pending_account(self.db, 'Ada Obi', 'ada@example.com', '08031234567', '90817', NOW + dt.timedelta(minutes=2), self.D1)
        self.assertEqual(self.db.lv2_accounts.count_documents({}), 1)
        self.assertTrue(v2.check_pin(again['pin_hash'], '90817'))
        v2.create_pending_account(self.db, 'Someone Else', 'ada@example.com', '08031234567', '73519', NOW + dt.timedelta(minutes=33), self.D2)
        self.assertEqual(self.db.lv2_accounts.find_one({'email': 'ada@example.com'})['name'], 'Someone Else')

    def test_a_payment_for_an_account_that_no_longer_exists_is_recorded_loudly_not_lost(self):
        account = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW, self.D1)
        reference, _secret = v2.new_intent(self.db, account, 'card', NOW)
        intent = self.db.lv2_intents.find_one({'reference': reference})
        self.db.lv2_accounts.delete_one({'_id': account['_id']})
        tx = {'status': 'success', 'reference': reference, 'amount': 200000, 'currency': 'NGN', 'channel': 'card',
              'metadata': {'product': 'laptopseal_v2', 'account_id': account['_id']}, 'customer': {'email': 'ada@example.com'}}
        with self.assertRaises(v2.V2Error) as caught:
            v2.fulfil_intent(self.db, intent, tx, NOW)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'orphan'))
        self.assertIn(reference, caught.exception.message)                           # the customer is given the reference to quote
        self.assertEqual(self.db.lv2_intents.find_one({'reference': reference})['state'], 'orphan_paid')
        self.assertEqual(self.db.lv2_audit.count_documents({'event': 'orphan_payment', 'reference': reference}), 1)

    def test_a_failed_payment_for_a_missing_account_is_just_an_error_not_an_orphan(self):
        account = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW, self.D1)
        reference, _secret = v2.new_intent(self.db, account, 'card', NOW)
        intent = self.db.lv2_intents.find_one({'reference': reference})
        self.db.lv2_accounts.delete_one({'_id': account['_id']})
        with self.assertRaises(v2.V2Error) as caught:
            v2.fulfil_intent(self.db, intent, {'status': 'failed', 'reference': reference}, NOW)
        self.assertNotEqual(caught.exception.code, 'orphan')
        self.assertEqual(self.db.lv2_audit.count_documents({'event': 'orphan_payment'}), 0)


class AccountAndPaymentTests(Base):
    def test_new_account_is_pending_until_paid(self):
        account = v2.create_pending_account(self.db, 'Ada Obi', 'Ada@Example.com', '08031234567', '48213', NOW)
        self.assertEqual(account['status'], 'pending')
        self.assertEqual(account['email'], 'ada@example.com')
        self.assertNotIn('48213', str(account))

    def test_signup_rejects_bad_details(self):
        for args in (('', 'a@b.com', '08031234567', '48213'), ('Ada', 'nope', '08031234567', '48213'),
                     ('Ada', 'a@b.com', '123', '48213'), ('Ada', 'a@b.com', '08031234567', '12345')):
            with self.assertRaises(v2.V2Error):
                v2.create_pending_account(self.db, *args, NOW)

    def test_an_active_account_blocks_a_second_signup_but_an_unpaid_one_can_be_redone(self):
        v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW)
        again = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '90817', NOW)
        self.assertEqual(self.db.lv2_accounts.count_documents({}), 1)
        self.assertTrue(v2.check_pin(again['pin_hash'], '90817'))
        self.paid_account('bola@example.com', '08099999999')
        with self.assertRaises(v2.V2Error) as caught:
            v2.create_pending_account(self.db, 'Bola', 'bola@example.com', '08055555555', '48213', NOW)
        self.assertEqual(caught.exception.code, 'exists')
        with self.assertRaises(v2.V2Error):
            v2.create_pending_account(self.db, 'Bola', 'other@example.com', '08099999999', '48213', NOW)

    def test_only_an_exact_successful_payment_for_this_account_is_accepted(self):
        account = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW)
        good = tx('r1', account)
        self.assertTrue(v2.transaction_matches(good, 'r1', account))
        for change in ({'status': 'failed'}, {'amount': 100000}, {'amount': 300000}, {'reference': 'other'},
                       {'currency': 'USD'}, {'metadata': {'product': 'laptopseal', 'account_id': account['_id']}},
                       {'metadata': {'product': 'laptopseal_v2', 'account_id': 'someone_else'}},
                       {'customer': {'email': 'thief@example.com'}}):
            self.assertFalse(v2.transaction_matches(dict(good, **change), 'r1', account), change)

    def test_payment_activates_account_and_starts_30_days_at_the_moment_of_payment(self):
        account = self.paid_account(paid_at=NOW)
        self.assertEqual(account['status'], 'active')
        self.assertEqual(account['access_until'], NOW + dt.timedelta(days=30))

    def test_paying_twice_for_the_same_reference_counts_once(self):
        account = self.paid_account()
        again = v2.record_payment(self.db, account, tx('ref-' + account['_id'], account), 'signup', NOW)
        self.assertFalse(again)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)

    def test_early_payment_runs_in_parallel_and_does_not_extend_from_the_old_end(self):
        account = self.paid_account(paid_at=NOW)
        day15 = NOW + dt.timedelta(days=15)
        v2.record_payment(self.db, account, tx('second', account, day15), 'renewal', day15)
        updated = self.db.lv2_accounts.find_one({'_id': account['_id']})
        self.assertEqual(updated['access_until'], day15 + dt.timedelta(days=30))     # day 45, not day 60
        self.assertEqual(self.db.lv2_payments.count_documents({}), 2)

    def test_card_that_can_be_charged_again_is_kept_encrypted_and_turns_on_auto_renew(self):
        account = self.paid_account(channel='card', reusable=True)
        self.assertTrue(account['auto_renew'])
        self.assertNotIn('AUTH_abc123', str(account['card']))
        self.assertEqual(Fernet(self.card_key.encode()).decrypt(account['card']['token'].encode()), b'AUTH_abc123')
        self.assertEqual(account['card']['last4'], '4081')

    def test_paying_by_card_later_does_not_switch_auto_renew_back_on(self):
        account = self.paid_account(channel='card', reusable=True)
        self.db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'auto_renew': False}})
        later = NOW + dt.timedelta(days=5)
        v2.record_payment(self.db, self.db.lv2_accounts.find_one({'_id': account['_id']}),
                          tx('again', account, later), 'renewal', later)
        self.assertFalse(self.db.lv2_accounts.find_one({'_id': account['_id']})['auto_renew'])

    def test_a_bank_transfer_customer_who_later_pays_by_card_gets_auto_renew(self):
        account = self.paid_account(channel='bank_transfer', reusable=False)
        later = NOW + dt.timedelta(days=5)
        v2.record_payment(self.db, account, tx('card-later', account, later), 'renewal', later)
        self.assertTrue(self.db.lv2_accounts.find_one({'_id': account['_id']})['auto_renew'])

    def test_card_that_cannot_be_charged_again_or_bank_transfer_means_manual_renewal(self):
        for args in ({'channel': 'card', 'reusable': False}, {'channel': 'bank_transfer', 'reusable': False}):
            self.setUp()
            account = self.paid_account(**args)
            self.assertFalse(account['auto_renew'])
            self.assertNotIn('card', account)

    def test_card_is_not_stored_when_no_encryption_key_is_configured(self):
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_CARD_KEY': ''}):
            account = self.paid_account()
        self.assertFalse(account['auto_renew'])
        self.assertNotIn('card', account)

    def test_card_accounts_get_a_24_hour_margin_and_others_do_not(self):
        card = self.paid_account('c@example.com', '08011111111', channel='card', reusable=True)
        manual = self.paid_account('m@example.com', '08022222222', channel='bank_transfer', reusable=False)
        self.assertEqual(v2.licence_end(card), NOW + dt.timedelta(days=30, hours=24))
        self.assertEqual(v2.licence_end(manual), NOW + dt.timedelta(days=30))

    def test_poll_secret_is_needed_to_look_at_a_payment(self):
        account = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW)
        reference, secret = v2.new_intent(self.db, account, 'card', NOW)
        self.assertEqual(v2.intent_for_poll(self.db, reference, secret)['reference'], reference)
        with self.assertRaises(v2.V2Error):
            v2.intent_for_poll(self.db, reference, 'wrong')
        with self.assertRaises(v2.V2Error):
            v2.intent_for_poll(self.db, 'nope', secret)

    def test_fulfilling_an_intent_activates_the_account_once(self):
        account = v2.create_pending_account(self.db, 'Ada', 'ada@example.com', '08031234567', '48213', NOW)
        reference, _ = v2.new_intent(self.db, account, 'card', NOW)
        intent = self.db.lv2_intents.find_one({'reference': reference})
        done = v2.fulfil_intent(self.db, intent, tx(reference, account), NOW)
        self.assertEqual(done['status'], 'active')
        v2.fulfil_intent(self.db, intent, tx(reference, account), NOW)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)
        with self.assertRaises(v2.V2Error):
            v2.fulfil_intent(self.db, intent, tx(reference, account, amount=1000), NOW)


class LicenceTests(Base):
    def test_licence_verifies_offline_and_rejects_every_kind_of_tampering(self):
        account = self.paid_account(channel='bank_transfer', reusable=False)
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        lic = v2.issue_licence(account, laptop, self.key, NOW)
        public = self.key.public_key()
        later = NOW + dt.timedelta(days=10)
        self.assertIsNotNone(v2.verify_licence(lic, public, later, laptop['_id']))
        self.assertIsNone(v2.verify_licence(lic, public, later, 'lap_other'))                         # other laptop
        self.assertIsNone(v2.verify_licence(lic, public, NOW + dt.timedelta(days=30, seconds=1)))     # expired
        forged = {'payload': dict(lic['payload'], valid_until='2099-01-01T00:00:00Z'), 'signature': lic['signature']}
        self.assertIsNone(v2.verify_licence(forged, public, later))
        stranger = Ed25519PrivateKey.generate()
        self.assertIsNone(v2.verify_licence(v2.issue_licence(account, laptop, stranger, NOW), public, later))
        self.assertIsNone(v2.verify_licence({'payload': {}}, public, later))
        self.assertIsNone(v2.verify_licence(None, public, later))

    def test_the_signed_licence_carries_hardware_digests_but_never_the_raw_serials(self):
        account = self.paid_account()
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        lic = v2.issue_licence(account, laptop, self.key, NOW, dict(HW_A, board_serial='Default string'))
        fp = lic['payload']['fp']
        self.assertEqual(set(fp), {'system_uuid', 'disk_serial', 'cpu_id', 'install_id'})      # junk board serial left out
        text = str(lic)
        for raw in ('AAAA-1111-UUID', 'DISK-SERIAL-77', 'BFEBFBFF000906EA', 'install-aaaaaaaaaaaaaaaa'):
            self.assertNotIn(raw, text)
        other = v2.fingerprint_digests('lap_other', HW_A)
        self.assertNotEqual(other['cpu_id'], fp['cpu_id'])                               # tied to this laptop id
        self.assertEqual(v2.fingerprint_digests(laptop['_id'], HW_A)['cpu_id'], fp['cpu_id'])
        self.assertIsNotNone(v2.verify_licence(lic, self.key.public_key(), NOW, laptop['_id']))
        self.assertNotIn('fp', v2.issue_licence(account, laptop, self.key, NOW)['payload'])    # optional

    def test_the_licence_says_what_was_paid_for_separately_from_when_it_locks(self):
        card = self.paid_account('c@example.com', '08011111111', channel='card', reusable=True)
        lap, _ = v2.activate_laptop(self.db, card, HW_A, NOW)
        payload = v2.issue_licence(card, lap, self.key, NOW)['payload']
        self.assertEqual(payload['plan_until'], v2.iso(NOW + dt.timedelta(days=30)))
        self.assertEqual(payload['valid_until'], v2.iso(NOW + dt.timedelta(days=30, hours=24)))      # card retry margin
        manual = self.paid_account('m@example.com', '08022222222', channel='bank_transfer', reusable=False)
        lap2, _ = v2.activate_laptop(self.db, manual, HW_B, NOW)
        payload = v2.issue_licence(manual, lap2, self.key, NOW)['payload']
        self.assertEqual(payload['plan_until'], payload['valid_until'])

    def test_sign_in_and_refresh_licences_include_the_digests(self):
        self.paid_account()
        _a, laptop, lic = v2.sign_in(self.db, 'ada@example.com', '48213', HW_A, self.key, NOW)
        self.assertIn('cpu_id', lic['payload']['fp'])
        _a, _l, fresh = v2.refresh_licence(self.db, lic, HW_A, self.key, NOW)
        self.assertEqual(fresh['payload']['fp'], lic['payload']['fp'])

    def test_licence_made_for_another_purpose_is_refused(self):
        account = self.paid_account()
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        lic = v2.issue_licence(account, laptop, self.key, NOW)
        payload = dict(lic['payload'], purpose='vendor-entitlement')
        import base64
        signature = base64.urlsafe_b64encode(self.key.sign(v2._encode(payload))).decode()
        self.assertIsNone(v2.verify_licence({'payload': payload, 'signature': signature}, self.key.public_key(), NOW))

    def test_no_licence_for_an_unpaid_or_ended_plan(self):
        account = self.paid_account(channel='bank_transfer', reusable=False)
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        with self.assertRaises(v2.V2Error) as caught:
            v2.issue_licence(account, laptop, self.key, NOW + dt.timedelta(days=31))
        self.assertEqual(caught.exception.status, 402)
        pending = v2.create_pending_account(self.db, 'Zed', 'z@example.com', '08077777777', '48213', NOW)
        with self.assertRaises(v2.V2Error):
            v2.issue_licence(pending, laptop, self.key, NOW)

    def test_after_a_laptops_payment_ends_a_renewal_carries_it_on_at_its_next_refresh_and_it_costs_no_place(self):
        account = self.paid_account(channel='bank_transfer', reusable=False)
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        old = v2.licence_for(self.db, account, laptop, self.key, NOW, HW_A)
        day31 = NOW + dt.timedelta(days=31)
        with self.assertRaises(v2.V2Error):
            v2.refresh_licence(self.db, old, HW_A, self.key, day31)                  # nothing renewed yet
        v2.record_payment(self.db, account, tx('renewal', account, day31, channel='bank_transfer', reusable=False),
                          'renewal', day31)
        with mock.patch.object(v2, 'ROLL_LAPTOPS_OVER_AUTOMATICALLY', False):        # strict mode: the laptop's own payment is over
            with self.assertRaises(v2.V2Error) as caught:
                v2.refresh_licence(self.db, old, HW_A, self.key, day31)
            self.assertEqual((caught.exception.status, caught.exception.code), (402, 'block_ended'))
            _acc, same, fresh = v2.sign_in(self.db, 'ada@example.com', '48213', HW_A, self.key, day31)
            self.assertEqual(same['_id'], laptop['_id'])                              # signing in again always works and costs nothing
            self.assertEqual(fresh['payload']['valid_until'], v2.iso(day31 + dt.timedelta(days=30)))
        _acc, again, fresh = v2.refresh_licence(self.db, old, HW_A, self.key, day31)    # normal mode: no sign-in needed at all
        self.assertEqual(again['_id'], laptop['_id'])
        self.assertEqual(fresh['payload']['valid_until'], v2.iso(day31 + dt.timedelta(days=30)))
        self.assertEqual(v2.places_summary(self.db, account['_id'], day31)['places_used'], 0)

    def test_refresh_refuses_other_laptops_and_removed_laptops(self):
        account = self.paid_account()
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        lic = v2.issue_licence(account, laptop, self.key, NOW)
        with self.assertRaises(v2.V2Error) as caught:
            v2.refresh_licence(self.db, lic, HW_B, self.key, NOW)                     # copied file on another laptop
        self.assertEqual(caught.exception.code, 'wrong_laptop')
        v2.remove_laptop(self.db, account['_id'], laptop['_id'], NOW)
        with self.assertRaises(v2.V2Error) as caught:
            v2.refresh_licence(self.db, lic, HW_A, self.key, NOW)
        self.assertEqual(caught.exception.code, 'removed')


class SignInAndLockoutTests(Base):
    def setUp(self):
        super().setUp()
        self.account = self.paid_account()

    def attempt(self, identifier='ada@example.com', pin='48213', when=NOW, hw=HW_A):
        return v2.sign_in(self.db, identifier, pin, hw, self.key, when)

    def test_sign_in_by_email_or_phone_gives_a_licence(self):
        _a, laptop, lic = self.attempt('ada@example.com')
        self.assertIsNotNone(v2.verify_licence(lic, self.key.public_key(), NOW, laptop['_id']))
        _a, again, _l = self.attempt('0803 123 4567')
        self.assertEqual(again['_id'], laptop['_id'])                                # same laptop recognised

    def test_wrong_code_and_unknown_account_look_identical(self):
        with self.assertRaises(v2.V2Error) as wrong:
            self.attempt(pin='11222')
        with self.assertRaises(v2.V2Error) as unknown:
            self.attempt('nobody@example.com')
        self.assertEqual((wrong.exception.status, wrong.exception.message, wrong.exception.code),
                         (unknown.exception.status, unknown.exception.message, unknown.exception.code))

    def test_five_wrong_tries_lock_for_15_minutes_even_for_the_right_code_and_then_open(self):
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222')
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt(pin='48213')                                                    # right code, but locked
        self.assertEqual(caught.exception.code, 'locked')
        self.attempt(pin='48213', when=NOW + dt.timedelta(minutes=16))                   # opens again

    def test_locks_get_longer_and_the_lock_looks_the_same_for_unknown_accounts(self):
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                self.attempt('ghost@example.com', '11222')
        with self.assertRaises(v2.V2Error) as ghost:
            self.attempt('ghost@example.com', '11222')
        self.assertEqual(ghost.exception.code, 'locked')                                 # no hint it does not exist
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222')
        later = NOW + dt.timedelta(minutes=16)
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222', when=later)
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt(pin='48213', when=later + dt.timedelta(minutes=20))             # second lock is 30 minutes
        self.assertEqual(caught.exception.code, 'locked')
        self.attempt(pin='48213', when=later + dt.timedelta(minutes=31))

    def test_the_same_number_written_differently_shares_one_set_of_tries(self):
        for text in ('08031234567', '+2348031234567', '2348031234567', '803 123 4567', '0803-123-4567'):
            with self.assertRaises(v2.V2Error):
                self.attempt(text, '11222')
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt('08031234567', '48213')
        self.assertEqual(caught.exception.code, 'locked')

    def test_twenty_wrong_tries_hard_lock_until_the_email_reset(self):
        moment = NOW
        for _ in range(20):
            moment += dt.timedelta(hours=30)
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222', when=moment)
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt(pin='48213', when=moment + dt.timedelta(days=5))
        self.assertEqual(caught.exception.code, 'hard_lock')
        codes = []
        v2.start_pin_reset(self.db, 'ada@example.com', moment, lambda account, code: codes.append(code))
        v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '90817', moment)
        self.attempt(pin='90817', when=moment)

    def test_a_good_sign_in_clears_earlier_wrong_tries(self):
        for _ in range(4):
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222')
        self.attempt()
        for _ in range(4):
            with self.assertRaises(v2.V2Error):
                self.attempt(pin='11222')
        self.attempt()                                                                   # still not locked

    def test_a_plan_that_has_ended_says_so_instead_of_giving_a_licence(self):
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt(when=NOW + dt.timedelta(days=40))
        self.assertEqual(caught.exception.status, 402)

    def test_an_unpaid_account_cannot_sign_in(self):
        v2.create_pending_account(self.db, 'Zed', 'z@example.com', '08077777777', '48213', NOW)
        with self.assertRaises(v2.V2Error) as caught:
            self.attempt('z@example.com')
        self.assertEqual(caught.exception.code, 'bad_login')


class PinResetTests(Base):
    def test_reset_flow_and_its_limits(self):
        account = self.paid_account()
        codes = []
        send = lambda acc, code: codes.append(code)
        v2.start_pin_reset(self.db, 'nobody@example.com', NOW, send)
        self.assertEqual(codes, [])                                                      # silent for unknown people
        v2.start_pin_reset(self.db, 'ada@example.com', NOW, send)
        self.assertEqual(len(codes), 1)
        with self.assertRaises(v2.V2Error):
            v2.confirm_pin_reset(self.db, 'ada@example.com', '000000', '90817', NOW)
        with self.assertRaises(v2.V2Error):
            v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '12345', NOW)      # weak new code
        with self.assertRaises(v2.V2Error):
            v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '90817', NOW + dt.timedelta(minutes=16))
        v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '90817', NOW + dt.timedelta(minutes=5))
        self.assertTrue(v2.check_pin(self.db.lv2_accounts.find_one({'_id': account['_id']})['pin_hash'], '90817'))
        with self.assertRaises(v2.V2Error):                                              # one use only
            v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '24680', NOW)

    def test_five_wrong_reset_codes_burn_the_reset(self):
        self.paid_account()
        codes = []
        v2.start_pin_reset(self.db, 'ada@example.com', NOW, lambda acc, code: codes.append(code))
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                v2.confirm_pin_reset(self.db, 'ada@example.com', '999999' if codes[0] != '999999' else '999998', '90817', NOW)
        with self.assertRaises(v2.V2Error):
            v2.confirm_pin_reset(self.db, 'ada@example.com', codes[0], '90817', NOW)


class ResetFloodingTests(Base):
    def test_reset_emails_cannot_be_used_to_flood_a_customers_inbox(self):
        self.paid_account()
        sent = []
        send = lambda account, code: sent.append(code)
        v2.start_pin_reset(self.db, 'ada@example.com', NOW, send)
        v2.start_pin_reset(self.db, 'ada@example.com', NOW + dt.timedelta(seconds=30), send)       # too soon: nothing
        self.assertEqual(len(sent), 1)
        for minutes in range(1, 12):
            v2.start_pin_reset(self.db, 'ada@example.com', NOW + dt.timedelta(minutes=minutes), send)
        self.assertEqual(len(sent), 5)                                                             # five in the first hour, no more
        v2.start_pin_reset(self.db, 'ada@example.com', NOW + dt.timedelta(hours=2), send)
        self.assertEqual(len(sent), 6)                                                             # and normal service later

    def test_the_throttling_looks_the_same_from_outside_as_an_unknown_account(self):
        self.paid_account()
        calls = []
        v2.start_pin_reset(self.db, 'ada@example.com', NOW, lambda a, c: calls.append(c))
        answer_throttled = v2.start_pin_reset(self.db, 'ada@example.com', NOW + dt.timedelta(seconds=5), lambda a, c: calls.append(c))
        answer_unknown = v2.start_pin_reset(self.db, 'nobody@example.com', NOW, lambda a, c: calls.append(c))
        self.assertEqual((answer_throttled, answer_unknown), (None, None))


class PaymentBlockTests(Base):
    """Every payment is its own block: 50 places for NEW laptops and 30 days. A laptop works until ITS payment's 30 days end."""

    def setUp(self):
        super().setUp()
        self.account = self.paid_account()
        self.ref1 = 'ref-' + self.account['_id']

    def hw(self, n):
        return {'system_uuid': 'UUID-%04d' % n, 'board_serial': 'BOARD-%04d' % n, 'disk_serial': 'DISK-%04d' % n, 'cpu_id': 'CPU-%04d' % n}

    def fill(self, start, stop, when=NOW):
        return [v2.activate_laptop(self.db, self.account, self.hw(n), when)[0]['_id'] for n in range(start, stop)]

    def pay(self, reference, when, **kwargs):
        v2.record_payment(self.db, self.account, tx(reference, self.account, when, **kwargs), 'renewal', when)

    def block(self, reference):
        return self.db.lv2_payments.find_one({'reference': reference})

    def test_every_payment_carries_50_places_and_30_days_of_its_own(self):
        block = self.block(self.ref1)
        self.assertEqual((block['places'], block['places_used']), (50, 0))
        self.assertEqual(block['period_end'], NOW + dt.timedelta(days=30))
        self.pay('ref-two', NOW + dt.timedelta(days=10))
        second = self.block('ref-two')
        self.assertEqual((second['places'], second['places_used'], second['period_end']), (50, 0, NOW + dt.timedelta(days=40)))
        self.pay('ref-two', NOW + dt.timedelta(days=10))                                   # the same payment repeated adds nothing
        self.assertEqual(self.db.lv2_payments.count_documents({'account_id': self.account['_id']}), 2)

    def test_blocks_stack_and_new_laptops_use_the_block_that_ends_soonest(self):
        self.fill(0, 40)
        later = NOW + dt.timedelta(days=10)
        self.pay('ref-two', later)
        places = v2.places_summary(self.db, self.account['_id'], later)
        self.assertEqual([b['left'] for b in places['blocks']], [10, 50])                    # 10 + 50 open at once
        self.assertEqual(places['places_left'], 60)
        self.fill(40, 100, later)                                                            # 60 more new laptops fit
        self.assertEqual((self.block(self.ref1)['places_used'], self.block('ref-two')['places_used']), (50, 50))
        with self.assertRaises(v2.V2Error) as caught:                                         # the 101st does not
            v2.activate_laptop(self.db, self.account, self.hw(100), later)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'laptop_limit'))
        self.assertIn('pay again', caught.exception.message)
        self.assertEqual(self.db.lv2_laptops.count_documents({}), 100)

    def test_a_place_is_given_back_if_saving_the_new_laptop_fails(self):
        import mongomock.collection as mc
        real = mc.Collection.insert_one

        def failing(collection, document, *args, **kwargs):
            if collection.name == 'lv2_laptops':
                raise RuntimeError('database hiccup')
            return real(collection, document, *args, **kwargs)
        with mock.patch.object(mc.Collection, 'insert_one', failing):
            with self.assertRaises(RuntimeError):
                v2.activate_laptop(self.db, self.account, HW_A, NOW)
        self.assertEqual(self.block(self.ref1)['places_used'], 0)

    def test_only_the_last_place_of_a_block_can_be_taken_once(self):
        self.fill(0, 49)
        v2.activate_laptop(self.db, self.account, self.hw(49), NOW)
        with self.assertRaises(v2.V2Error):
            v2.activate_laptop(self.db, self.account, self.hw(50), NOW)
        self.assertEqual(self.block(self.ref1)['places_used'], 50)

    def test_unused_places_vanish_when_their_block_ends(self):
        self.fill(0, 5)
        self.pay('ref-two', NOW + dt.timedelta(days=25))
        day32 = NOW + dt.timedelta(days=32)
        places = v2.places_summary(self.db, self.account['_id'], day32)
        self.assertEqual((len(places['blocks']), places['places_left']), (1, 50))             # the first block's 45 are gone
        self.assertEqual(self.block(self.ref1)['places_used'], 5)

    def test_a_laptop_the_account_has_used_before_never_costs_a_place_again(self):
        first, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        v2.remove_laptop(self.db, self.account['_id'], first['_id'], NOW)
        v2.restore_laptop(self.db, self.account['_id'], first['_id'], NOW)
        self.assertEqual(self.block(self.ref1)['places_used'], 1)                              # removing and restoring cost nothing
        self.pay('ref-two', NOW + dt.timedelta(days=25))
        day32 = NOW + dt.timedelta(days=32)
        _acct, again, _lic = v2.sign_in(self.db, 'ada@example.com', '48213', HW_A, self.key, day32)
        self.assertEqual(again['_id'], first['_id'])
        self.assertEqual(again['block'], 'ref-two')                                            # moved to the payment that is still running
        self.assertEqual((self.block('ref-two')['places_used'], self.block(self.ref1)['places_used']), (0, 1))

    def test_a_laptop_works_only_until_the_end_of_its_own_payment(self):
        account = self.paid_account('bola@example.com', '08099999999', channel='bank_transfer', reusable=False)
        old, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        later = NOW + dt.timedelta(days=10)
        v2.record_payment(self.db, account, tx('bola-two', account, later, channel='bank_transfer', reusable=False), 'renewal', later)
        v2.activate_laptop(self.db, account, HW_B, later)                                      # block 1 has places left, so this one uses it too
        account = self.db.lv2_accounts.find_one({'_id': account['_id']})
        both = {d['label'] or d['_id']: d for d in self.db.lv2_laptops.find({'account_id': account['_id']})}
        ends = sorted(v2.laptop_licence_end(self.db, account, d) for d in both.values())
        self.assertEqual(ends, [NOW + dt.timedelta(days=30)] * 2)
        # fill block 1 so the next laptop has to use block 2, which runs 10 days longer
        for n in range(48):
            v2.activate_laptop(self.db, account, self.hw(n), later)
        newer, _ = v2.activate_laptop(self.db, account, self.hw(900), later)
        self.assertEqual(newer['block'], 'bola-two')
        licence = v2.licence_for(self.db, account, newer, self.key, later, self.hw(900))
        self.assertEqual(licence['payload']['valid_until'], v2.iso(later + dt.timedelta(days=30)))
        older = self.db.lv2_laptops.find_one({'_id': old['_id']})
        licence = v2.licence_for(self.db, account, older, self.key, later, HW_A)
        self.assertEqual(licence['payload']['valid_until'], v2.iso(NOW + dt.timedelta(days=30)))     # NOT extended by the newer payment
        self.assertEqual(licence['payload']['plan_until'], v2.iso(NOW + dt.timedelta(days=30)))
        after = NOW + dt.timedelta(days=31)
        with self.assertRaises(v2.V2Error) as caught:
            v2.licence_for(self.db, account, older, self.key, after, HW_A)
        self.assertEqual((caught.exception.status, caught.exception.code), (402, 'block_ended'))
        v2.licence_for(self.db, account, self.db.lv2_laptops.find_one({'_id': newer['_id']}), self.key, after, self.hw(900))   # the newer one still works

    def test_a_background_refresh_moves_a_laptop_to_the_payment_that_lasts_longest_and_costs_no_place(self):
        first, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        lic = v2.licence_for(self.db, self.account, first, self.key, NOW, HW_A)
        self.pay('ref-two', NOW + dt.timedelta(days=25))
        day26 = NOW + dt.timedelta(days=26)                                                    # the old payment is still running
        _acc, laptop, fresh = v2.refresh_licence(self.db, lic, HW_A, self.key, day26)
        self.assertEqual(laptop['block'], 'ref-two')                                           # so there is no gap when it ends
        self.assertEqual(fresh['payload']['plan_until'], v2.iso(NOW + dt.timedelta(days=55)))
        self.assertEqual((self.block('ref-two')['places_used'], self.block(self.ref1)['places_used']), (0, 1))
        again = v2.refresh_licence(self.db, fresh, HW_A, self.key, NOW + dt.timedelta(days=32))[1]     # and after the old one is over
        self.assertEqual(again['block'], 'ref-two')

    def test_with_the_switch_off_a_laptop_stays_locked_after_its_payment_until_someone_signs_in_again(self):
        first, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        lic = v2.licence_for(self.db, self.account, first, self.key, NOW, HW_A)
        self.pay('ref-two', NOW + dt.timedelta(days=25))
        day32 = NOW + dt.timedelta(days=32)
        with mock.patch.object(v2, 'ROLL_LAPTOPS_OVER_AUTOMATICALLY', False):
            with self.assertRaises(v2.V2Error) as caught:
                v2.refresh_licence(self.db, lic, HW_A, self.key, day32)
            self.assertEqual((caught.exception.status, caught.exception.code), (402, 'block_ended'))
            self.assertEqual(self.db.lv2_laptops.find_one({'_id': first['_id']})['block'], self.ref1)
            _a, laptop, _l = v2.sign_in(self.db, 'ada@example.com', '48213', HW_A, self.key, day32)
            self.assertEqual(laptop['block'], 'ref-two')

    def test_reversing_a_payment_locks_everything_tied_to_it_and_closes_its_unused_places(self):
        first_ids = self.fill(0, 50)                                                           # fills block 1 completely
        second_at = NOW + dt.timedelta(days=5)
        self.pay('ref-two', second_at)
        second_ids = self.fill(50, 52, second_at)                                              # these two use block 2
        lic = v2.licence_for(self.db, self.account, self.db.lv2_laptops.find_one({'_id': first_ids[0]}), self.key, second_at, self.hw(0))
        account = v2.reverse_payment(self.db, self.ref1, second_at, 'chargeback')
        self.assertIsNotNone(account)
        locked = {d['_id'] for d in self.db.lv2_laptops.find({'locked_at': {'$ne': None}})}
        self.assertEqual(locked, set(first_ids))                                               # only the ones tied to block 1
        self.assertEqual(self.db.lv2_audit.find_one({'event': 'payment_reversed'})['laptops_locked'], 50)
        with self.assertRaises(v2.V2Error) as caught:
            v2.sign_in(self.db, 'ada@example.com', '48213', self.hw(0), self.key, second_at)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'laptop_locked'))
        with self.assertRaises(v2.V2Error) as caught:
            v2.refresh_licence(self.db, lic, self.hw(0), self.key, second_at)
        self.assertEqual(caught.exception.code, 'laptop_locked')
        v2.sign_in(self.db, 'ada@example.com', '48213', self.hw(50), self.key, second_at)      # the other block's laptops carry on
        self.assertEqual(v2.places_summary(self.db, self.account['_id'], second_at)['places_left'], 48)
        self.assertIsNone(v2.reverse_payment(self.db, self.ref1, second_at))                   # already reversed
        v2.activate_laptop(self.db, self.account, self.hw(900), second_at)                     # new laptops draw only from the live block
        self.assertEqual((self.block('ref-two')['places_used'], self.block(self.ref1)['places_used']), (3, 50))

    def test_a_locked_laptop_comes_back_through_clear_lock_or_a_dispute_won(self):
        ids = self.fill(0, 3)
        second_at = NOW + dt.timedelta(days=5)
        self.pay('ref-two', second_at)
        v2.reverse_payment(self.db, self.ref1, second_at, 'dispute')
        v2.clear_laptop_lock(self.db, ids[0], second_at)                                        # the admin clears one laptop
        _a, laptop, _l = v2.sign_in(self.db, 'ada@example.com', '48213', self.hw(0), self.key, second_at)
        self.assertEqual(laptop['block'], 'ref-two')                                            # moved to the payment that still counts
        self.assertEqual(self.block('ref-two')['places_used'], 0)                              # and it cost no place
        with self.assertRaises(v2.V2Error):
            v2.sign_in(self.db, 'ada@example.com', '48213', self.hw(1), self.key, second_at)   # the others are still locked
        with self.assertRaises(v2.V2Error) as caught:
            v2.clear_laptop_lock(self.db, ids[0], second_at)                                    # not locked any more
        self.assertEqual(caught.exception.status, 404)
        self.assertIsNotNone(v2.unreverse_payment(self.db, self.ref1, second_at))               # dispute decided in our favour
        _a, laptop, _l = v2.sign_in(self.db, 'ada@example.com', '48213', self.hw(1), self.key, second_at)
        self.assertEqual(laptop['block'], 'ref-two')                                            # the later-ending payment is where it lives now
        self.assertEqual(self.db.lv2_laptops.count_documents({'locked_at': {'$ne': None, '$exists': True}}), 0)
        self.assertEqual(self.block(self.ref1)['places_used'], 3)
        self.assertEqual(self.block(self.ref1)['status'], 'paid')
        self.assertIsNone(v2.unreverse_payment(self.db, self.ref1, second_at))                  # nothing left to undo
        self.assertIsNone(v2.unreverse_payment(self.db, 'no-such-payment', second_at))

    def test_with_every_payment_reversed_nobody_can_sign_in(self):
        first, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        v2.reverse_payment(self.db, self.ref1, NOW, 'refund')
        with self.assertRaises(v2.V2Error) as caught:
            v2.sign_in(self.db, 'ada@example.com', '48213', HW_B, self.key, NOW)
        self.assertEqual(caught.exception.status, 402)
        self.assertEqual(v2.places_summary(self.db, self.account['_id'], NOW)['places_left'], 0)

    def test_the_dashboard_warning_counts_places_used_in_the_current_payments(self):
        self.fill(0, 40)
        flags = v2.account_flags(self.db, self.db.lv2_accounts.find_one({'_id': self.account['_id']}), NOW + dt.timedelta(days=8))
        self.assertEqual(flags, ['40 new-laptop places used in current payments'])


class LaptopTests(Base):
    def setUp(self):
        super().setUp()
        self.account = self.paid_account()

    def test_same_laptop_after_a_part_swap_is_still_recognised_but_a_different_laptop_is_new(self):
        first, created = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        self.assertTrue(created)
        swapped = dict(HW_A, disk_serial='NEW-SSD-SERIAL-1', install_id='install-reinstalled-xxxx')
        same, created = v2.activate_laptop(self.db, self.account, swapped, NOW)
        self.assertFalse(created)
        self.assertEqual(same['_id'], first['_id'])
        other, created = v2.activate_laptop(self.db, self.account, HW_B, NOW)
        self.assertTrue(created)
        self.assertNotEqual(other['_id'], first['_id'])
        self.assertEqual(self.count(), 2)

    def test_only_one_matching_part_is_not_enough(self):
        first, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        look_alike = dict(HW_B, system_uuid=HW_A['system_uuid'])
        other, created = v2.activate_laptop(self.db, self.account, look_alike, NOW)
        self.assertTrue(created)

    def test_junk_values_that_cheap_laptops_report_are_ignored(self):
        parts, _ = v2.normalise_components({'system_uuid': 'To be filled by O.E.M.', 'board_serial': 'Default string',
                                            'disk_serial': 'DISK-GOOD-1', 'cpu_id': 'CPU-GOOD-1'})
        self.assertEqual(set(parts), {'disk_serial', 'cpu_id'})
        for junk in ('', '0000000000', 'ffffffff', '123456789', 'None', 'Not Specified', 'xxxxxxxx', 'abc'):
            self.assertIsNone(v2._usable(junk), junk)
        # two laptops with the same junk board serial must not be confused with each other
        a, _ = v2.activate_laptop(self.db, self.account, dict(HW_A, board_serial='Default string'), NOW)
        b, created = v2.activate_laptop(self.db, self.account, dict(HW_B, board_serial='Default string'), NOW)
        self.assertTrue(created)

    def test_a_laptop_with_almost_nothing_to_read_falls_back_to_the_install_id_and_is_marked_weak(self):
        weak = {'system_uuid': 'Default string', 'disk_serial': 'DISK-ONLY-1', 'install_id': 'install-weak-1234567890'}
        laptop, created = v2.activate_laptop(self.db, self.account, weak, NOW)
        self.assertTrue(created)
        self.assertTrue(laptop['weak'])
        again, created = v2.activate_laptop(self.db, self.account, weak, NOW)
        self.assertFalse(created)
        with self.assertRaises(v2.V2Error):
            v2.activate_laptop(self.db, self.account, {'system_uuid': 'Default string'}, NOW)

    def fill(self, how_many):
        ids = []
        for number in range(how_many):
            laptop, _ = v2.activate_laptop(self.db, self.account, {
                'system_uuid': 'UUID-%04d' % number, 'board_serial': 'BOARD-%04d' % number,
                'disk_serial': 'DISK-%04d' % number, 'cpu_id': 'CPU-%04d' % number}, NOW)
            ids.append(laptop['_id'])
        return ids

    def count(self):
        return v2.places_summary(self.db, self.account['_id'], NOW)['places_used']

    def test_the_51st_laptop_is_refused(self):
        self.fill(v2.MAX_LAPTOPS)
        extra = {'system_uuid': 'UUID-X', 'board_serial': 'BOARD-X', 'disk_serial': 'DISK-X', 'cpu_id': 'CPU-X'}
        with self.assertRaises(v2.V2Error) as caught:
            v2.activate_laptop(self.db, self.account, extra, NOW)
        self.assertEqual(caught.exception.code, 'laptop_limit')
        self.assertEqual(self.db.lv2_laptops.count_documents({}), 50)
        self.assertEqual(self.count(), 50)

    def test_removing_a_laptop_never_gives_its_place_back(self):
        ids = self.fill(v2.MAX_LAPTOPS)
        extra = {'system_uuid': 'UUID-X', 'board_serial': 'BOARD-X', 'disk_serial': 'DISK-X', 'cpu_id': 'CPU-X'}
        # remove laptops one after another, trying to slip a new one in each time: it must never work
        for laptop_id in ids[:10]:
            v2.remove_laptop(self.db, self.account['_id'], laptop_id, NOW)
            with self.assertRaises(v2.V2Error) as caught:
                v2.activate_laptop(self.db, self.account, extra, NOW)
            self.assertEqual(caught.exception.code, 'laptop_limit')
        self.assertEqual(self.count(), 50)                                   # still 50 places used
        self.assertEqual(len(v2.list_laptops(self.db, self.account['_id'])), 40)
        self.assertEqual(len(v2.list_removed_laptops(self.db, self.account['_id'])), 10)
        self.assertEqual(self.db.lv2_laptops.count_documents({}), 50)         # and none was ever deleted

    def test_removing_only_stops_the_laptop_and_does_not_touch_the_count(self):
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        self.assertEqual(self.count(), 1)
        v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        self.assertEqual(self.count(), 1)
        with self.assertRaises(v2.V2Error) as again:
            v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)   # already removed
        self.assertEqual(again.exception.status, 404)
        with self.assertRaises(v2.V2Error):
            v2.remove_laptop(self.db, self.account['_id'], 'lap_nope', NOW)
        self.assertEqual(self.count(), 1)

    def test_a_removed_laptop_cannot_sign_itself_back_in_even_with_the_right_code(self):
        self.fill(1)
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        with self.assertRaises(v2.V2Error) as caught:
            v2.activate_laptop(self.db, self.account, HW_A, NOW)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'laptop_removed'))
        with self.assertRaises(v2.V2Error) as caught:
            v2.sign_in(self.db, 'ada@example.com', '48213', HW_A, self.key, NOW)
        self.assertEqual(caught.exception.code, 'laptop_removed')
        self.assertEqual(self.count(), 2)                                    # no new place used, nothing changed

    def test_a_removed_laptop_that_is_part_swapped_is_still_recognised_as_removed(self):
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        swapped = dict(HW_A, disk_serial='NEW-SSD-SERIAL-1', install_id='install-reinstalled-xxxx')
        with self.assertRaises(v2.V2Error) as caught:
            v2.activate_laptop(self.db, self.account, swapped, NOW)
        self.assertEqual(caught.exception.code, 'laptop_removed')

    def test_the_owner_can_restore_a_removed_laptop_and_it_costs_no_place_even_when_the_account_is_full(self):
        ids = self.fill(v2.MAX_LAPTOPS)
        v2.remove_laptop(self.db, self.account['_id'], ids[5], NOW)
        self.assertEqual(self.count(), 50)
        v2.restore_laptop(self.db, self.account['_id'], ids[5], NOW)
        self.assertEqual(self.count(), 50)                                   # never changed
        self.assertEqual(len(v2.list_laptops(self.db, self.account['_id'])), 50)
        # and the restored laptop works again
        again, created = v2.activate_laptop(self.db, self.account, {
            'system_uuid': 'UUID-0005', 'board_serial': 'BOARD-0005', 'disk_serial': 'DISK-0005', 'cpu_id': 'CPU-0005'}, NOW)
        self.assertEqual((again['_id'], created), (ids[5], False))
        with self.assertRaises(v2.V2Error) as caught:                        # restoring something not removed
            v2.restore_laptop(self.db, self.account['_id'], ids[5], NOW)
        self.assertEqual(caught.exception.status, 404)

    def test_restoring_another_accounts_laptop_is_refused(self):
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        other = self.paid_account('bola@example.com', '08099999999')
        with self.assertRaises(v2.V2Error):
            v2.restore_laptop(self.db, other['_id'], laptop['_id'], NOW)

    def test_a_removed_laptop_stops_working_at_its_next_refresh(self):
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        lic = v2.issue_licence(self.account, laptop, self.key, NOW, HW_A)
        v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        with self.assertRaises(v2.V2Error) as caught:
            v2.refresh_licence(self.db, lic, HW_A, self.key, NOW)
        self.assertEqual(caught.exception.code, 'removed')
        v2.restore_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        v2.refresh_licence(self.db, lic, HW_A, self.key, NOW)               # works again once the owner restores it

    def test_one_account_cannot_remove_another_accounts_laptop(self):
        laptop, _ = v2.activate_laptop(self.db, self.account, HW_A, NOW)
        other = self.paid_account('bola@example.com', '08099999999')
        with self.assertRaises(v2.V2Error):
            v2.remove_laptop(self.db, other['_id'], laptop['_id'], NOW)

    def test_owner_is_told_about_each_new_laptop_but_not_repeat_sign_ins_and_a_failed_email_changes_nothing(self):
        told = []
        v2.activate_laptop(self.db, self.account, HW_A, NOW, notify=lambda acc, lap, when: told.append(lap['_id']))
        v2.activate_laptop(self.db, self.account, HW_A, NOW, notify=lambda acc, lap, when: told.append(lap['_id']))
        self.assertEqual(len(told), 1)

        def broken(*_):
            raise RuntimeError('email service down')
        laptop, created = v2.activate_laptop(self.db, self.account, HW_B, NOW, notify=broken)
        self.assertTrue(created)

    def test_dashboard_flags_are_warnings_only(self):
        for number in range(11):
            v2.activate_laptop(self.db, self.account, {
                'system_uuid': 'U-%04d' % number, 'board_serial': 'B-%04d' % number,
                'disk_serial': 'D-%04d' % number, 'cpu_id': 'C-%04d' % number}, NOW)
        flags = v2.account_flags(self.db, self.db.lv2_accounts.find_one({'_id': self.account['_id']}), NOW)
        self.assertEqual(flags, ['11 new laptops in 7 days'])
        self.assertEqual(v2.account_flags(self.db, self.account, NOW + dt.timedelta(days=8)), [])
        for number in range(11, 40):
            v2.activate_laptop(self.db, self.account, {
                'system_uuid': 'U-%04d' % number, 'board_serial': 'B-%04d' % number,
                'disk_serial': 'D-%04d' % number, 'cpu_id': 'C-%04d' % number}, NOW)
        later = v2.account_flags(self.db, self.account, NOW + dt.timedelta(days=8))
        self.assertEqual(later, ['40 new-laptop places used in current payments'])
        # removing laptops does not make the warnings go away: their places stay used
        for laptop in v2.list_laptops(self.db, self.account['_id'])[:30]:
            v2.remove_laptop(self.db, self.account['_id'], laptop['_id'], NOW)
        self.assertEqual(v2.account_flags(self.db, self.account, NOW + dt.timedelta(days=8)), ['40 new-laptop places used in current payments'])


class UsageTests(Base):
    def test_usage_upload_is_safe_to_repeat_and_ignores_rubbish(self):
        account = self.paid_account()
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        batch = [{'id': 'e1', 'check': 'temperature', 'at': '2026-12-08T10:00:00Z', 'version': '2.0.0'},
                 {'id': 'e2', 'check': 'ssd', 'at': 'not a date'}, {'check': 'no id'}, 'junk', {'id': 'e3'}]
        self.assertEqual(v2.accept_usage(self.db, laptop, batch, NOW), 2)
        self.assertEqual(v2.accept_usage(self.db, laptop, batch, NOW), 0)
        self.assertEqual(self.db.lv2_usage.count_documents({}), 2)
        with self.assertRaises(v2.V2Error):
            v2.accept_usage(self.db, laptop, 'nope', NOW)

    def test_an_event_from_the_future_is_clamped_to_now(self):
        account = self.paid_account()
        laptop, _ = v2.activate_laptop(self.db, account, HW_A, NOW)
        v2.accept_usage(self.db, laptop, [{'id': 'f1', 'check': 'ssd', 'at': '2099-01-01T00:00:00Z'}], NOW)
        self.assertEqual(self.db.lv2_usage.find_one({})['at'], NOW)


class RateLimitTests(Base):
    def test_sender_is_limited_per_window_and_stored_only_as_a_hash(self):
        window = dt.timedelta(hours=1)
        results = [v2.rate_ok(self.db, 'signin', '203.0.113.9', 3, window, NOW) for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])
        self.assertTrue(v2.rate_ok(self.db, 'signin', '203.0.113.10', 3, window, NOW))
        self.assertNotIn('203.0.113.9', str(list(self.db.lv2_rate.find({}))))
        self.assertTrue(v2.rate_ok(self.db, 'signin', '203.0.113.9', 3, window, NOW + dt.timedelta(hours=2)))


if __name__ == '__main__':
    unittest.main()
