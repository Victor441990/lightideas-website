"""Activation KEY for a vendor package: format, storage, claiming rules and the license check.

Everything here runs on an in-memory database with made-up secrets."""

import datetime as dt
import os
import re
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mongomock
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import laptopseal_vendor_access as access  # noqa: E402
from laptopseal_vendor import ensure_vendor_indexes  # noqa: E402

NOW = dt.datetime(2026, 12, 4, 12, 0)
LAPTOP_A, LAPTOP_B, LAPTOP_C = 'a' * 32, 'b' * 32, 'c' * 32
RUN_INLINE = lambda callback: callback(None)          # the in-memory database has no sessions


class KeyFormatTests(unittest.TestCase):
    def test_generated_keys_are_long_random_and_easy_to_read(self):
        keys = {access.generate_key() for _ in range(300)}
        self.assertEqual(len(keys), 300)
        for key in keys:
            self.assertRegex(key, r'^LSK(-[0-9A-HJKMNP-TV-Z]{4}){5}$')
            for confusing in 'ILOU':
                self.assertNotIn(confusing, key.replace('LSK', ''))
        self.assertEqual(len(re.sub('[^0-9A-Z]', '', next(iter(keys)))) - 3, 20)   # 20 x 5 bits = 100 bits

    def test_typing_variations_are_forgiven(self):
        key = access.generate_key()
        canonical = access.canonical_key(key)
        self.assertEqual(len(canonical), 23)
        for variant in (key.lower(), key.replace('-', ''), '  ' + key + '  ', key.replace('-', ' '),
                        key.replace('-', '_')):
            self.assertEqual(access.canonical_key(variant), canonical, variant)
        self.assertEqual(access.canonical_key('lsk-0000-0000-0000-0000-0000'),
                         access.canonical_key('LSK-OOOO-OOOO-OOOO-OOOO-OOOO'))   # O is read as 0
        self.assertEqual(access.canonical_key('LSK-1111-1111-1111-1111-1111'),
                         access.canonical_key('LSK-IIII-LLLL-IIII-LLLL-IIII'))   # I and L as 1

    def test_things_that_are_not_keys_are_not_keys(self):
        for value in (None, 12345, '', 'LSK', 'LS_' + 'A' * 40, 'LSK-1234', 'LSK-' + 'A' * 40,
                      'XSK-0000-0000-0000-0000-0000', 'LSK-UUUU-0000-0000-0000-0000',
                      'Chukwuemeka-an-owner-key-of-some-length', 'x' * 500):
            self.assertFalse(access.looks_like_key(value), value)
        self.assertTrue(access.looks_like_key(access.generate_key()))


class AccessBase(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            'LAPTOPSEAL_LICENSE_PEPPER': 'synthetic-pepper-long-enough-0123456789',
            'LAPTOPSEAL_DELIVERY_KEY': Fernet.generate_key().decode(),
            'LAPTOPSEAL_TEST_MODE': '0'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = mongomock.MongoClient()['lightideas']
        ensure_vendor_indexes(self.db)
        self.cipher = access.cipher_from_env()

    def package(self, max_devices=5, plan='basic', days=30, status='active',
                environment='production', with_key=True, **extra):
        doc = {'_id': uuid.uuid4().hex, 'vendor_id': 'vendor-1', 'plan_id': plan,
               'amount_kobo': 800000, 'currency': 'NGN', 'max_devices': max_devices,
               'allocated_count': 0, 'issued_at': NOW, 'expires_at': NOW + dt.timedelta(days=days),
               'purchase_reference': 'LSV_ref_' + uuid.uuid4().hex[:8], 'source': 'paystack_verified',
               'environment': environment, 'status': status}
        doc.update(extra)
        key = None
        if with_key:
            doc.update(access.new_key_fields(self.cipher))
            key = access.reveal_key(doc, self.cipher)
        self.db.ls_vendor_packages.insert_one(doc)
        return doc, key

    def redeem(self, key, laptop, **kwargs):
        return access.redeem_key(self.db, key, laptop, now=NOW, transaction_runner=RUN_INLINE, **kwargs)

    def fresh(self, package):
        return self.db.ls_vendor_packages.find_one({'_id': package['_id']})


class KeyStorageTests(AccessBase):
    def test_only_a_hash_and_an_encrypted_copy_are_stored_never_the_key(self):
        package, key = self.package()
        stored = repr(self.fresh(package))
        self.assertNotIn(key, stored)
        self.assertNotIn(access.canonical_key(key), stored)
        self.assertEqual(self.fresh(package)['key_hash'], access.key_hash(key))
        self.assertIsNone(self.fresh(package)['key_device_hash'])

    def test_the_same_key_can_be_shown_again_but_only_with_the_right_secret(self):
        package, key = self.package()
        self.assertEqual(access.reveal_key(self.fresh(package), self.cipher), key)
        self.assertIsNone(access.reveal_key(self.fresh(package), Fernet(Fernet.generate_key())))
        self.assertIsNone(access.reveal_key(self.fresh(package), None))
        self.assertIsNone(access.reveal_key({}, self.cipher))

    def test_no_delivery_secret_means_no_key_can_be_created(self):
        with self.assertRaises(RuntimeError):
            access.new_key_fields(None)
        with patch.dict(os.environ, {'LAPTOPSEAL_DELIVERY_KEY': ''}):
            self.assertFalse(access.access_is_configured())
            self.assertIsNone(access.cipher_from_env())
        with patch.dict(os.environ, {'LAPTOPSEAL_DELIVERY_KEY': 'not-a-fernet-key'}):
            self.assertFalse(access.access_is_configured())
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSE_PEPPER': 'short'}):
            self.assertFalse(access.access_is_configured())
        self.assertTrue(access.access_is_configured())

    def test_key_hash_needs_the_pepper_and_differs_between_keys(self):
        first, second = access.generate_key(), access.generate_key()
        self.assertNotEqual(access.key_hash(first), access.key_hash(second))
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSE_PEPPER': ''}), self.assertRaises(RuntimeError):
            access.key_hash(first)

    def test_the_hash_index_forbids_two_packages_with_one_key(self):
        package, key = self.package()
        clone = dict(package, _id=uuid.uuid4().hex, purchase_reference='LSV_other_000001')
        with self.assertRaises(Exception):
            self.db.ls_vendor_packages.insert_one(clone)

    def test_an_older_package_gets_a_key_once_and_keeps_it(self):
        package, _ = self.package(with_key=False)
        key = access.ensure_key(self.db, self.fresh(package), self.cipher)
        self.assertTrue(access.looks_like_key(key))
        again = access.ensure_key(self.db, self.fresh(package), self.cipher)
        self.assertEqual(again, key)                                  # never replaced
        keyed, existing = self.package()
        self.assertEqual(access.ensure_key(self.db, self.fresh(keyed), self.cipher), existing)


class RedeemTests(AccessBase):
    def test_first_laptop_takes_one_slot_and_the_key_is_tied_to_it(self):
        package, key = self.package()
        result = self.redeem(key, LAPTOP_A)
        self.assertTrue(result['new_slot'])
        self.assertEqual(result['allocation']['slot'], 1)
        self.assertEqual(result['allocation']['via'], 'key')
        fresh = self.fresh(package)
        self.assertEqual(fresh['allocated_count'], 1)
        self.assertEqual(fresh['key_device_hash'], result['allocation']['device_hash'])
        self.assertIsNotNone(fresh['key_bound_at'])
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({'package_id': package['_id']}), 1)

    def test_the_same_laptop_can_use_it_again_with_no_extra_slot_even_if_typed_differently(self):
        package, key = self.package()
        self.redeem(key, LAPTOP_A)
        for typed in (key, key.lower(), key.replace('-', ''), ' ' + key + ' '):
            result = self.redeem(typed, LAPTOP_A)
            self.assertFalse(result['new_slot'])
        self.assertEqual(self.fresh(package)['allocated_count'], 1)

    def test_a_different_laptop_is_refused_and_uses_nothing(self):
        package, key = self.package()
        self.redeem(key, LAPTOP_A)
        with self.assertRaises(access.KeyRefused) as refused:
            self.redeem(key, LAPTOP_B)
        self.assertEqual(refused.exception.reason, 'other_laptop')
        self.assertEqual(self.fresh(package)['allocated_count'], 1)
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({'package_id': package['_id']}), 1)

    def test_a_laptop_already_activated_by_qr_can_tie_the_key_without_a_new_slot(self):
        package, key = self.package()
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'allocated_count': 1}})
        from laptopseal_vendor import device_digest
        self.db.ls_vendor_allocations.insert_one({
            '_id': uuid.uuid4().hex, 'package_id': package['_id'], 'vendor_id': 'vendor-1',
            'device_hash': device_digest(LAPTOP_A), 'slot': 1, 'allocated_at': NOW})
        result = self.redeem(key, LAPTOP_A)
        self.assertFalse(result['new_slot'])
        self.assertEqual(self.fresh(package)['allocated_count'], 1)
        self.assertEqual(self.fresh(package)['key_device_hash'], device_digest(LAPTOP_A))

    def test_when_every_slot_is_taken_the_key_is_refused_and_stays_unused(self):
        package, key = self.package(max_devices=1)
        from laptopseal_vendor import device_digest
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'allocated_count': 1}})
        self.db.ls_vendor_allocations.insert_one({
            '_id': uuid.uuid4().hex, 'package_id': package['_id'], 'vendor_id': 'vendor-1',
            'device_hash': device_digest(LAPTOP_B), 'slot': 1, 'allocated_at': NOW})
        with self.assertRaises(access.KeyRefused) as refused:
            self.redeem(key, LAPTOP_C)
        self.assertEqual(refused.exception.reason, 'no_slots')
        self.assertIsNone(self.fresh(package)['key_device_hash'])
        self.assertEqual(self.fresh(package)['allocated_count'], 1)

    def test_a_single_laptop_package_works_exactly_once_then_only_for_that_laptop(self):
        package, key = self.package(max_devices=1, plan='single')
        self.redeem(key, LAPTOP_A)
        self.assertFalse(self.redeem(key, LAPTOP_A)['new_slot'])
        with self.assertRaises(access.KeyRefused):
            self.redeem(key, LAPTOP_B)

    def test_it_stops_at_the_package_limit_for_a_multi_laptop_package_too(self):
        package, key = self.package(max_devices=2)
        self.redeem(key, LAPTOP_A)                                      # slot 1 (key)
        from laptopseal_vendor import device_digest
        self.db.ls_vendor_allocations.insert_one({                      # slot 2 taken by a QR laptop
            '_id': uuid.uuid4().hex, 'package_id': package['_id'], 'vendor_id': 'vendor-1',
            'device_hash': device_digest(LAPTOP_B), 'slot': 2, 'allocated_at': NOW})
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'allocated_count': 2}})
        self.assertFalse(self.redeem(key, LAPTOP_A)['new_slot'])        # its own laptop is still fine
        self.assertEqual(self.fresh(package)['allocated_count'], 2)

    def test_expired_revoked_unknown_and_malformed_are_refused_with_the_right_reason(self):
        expired, expired_key = self.package(days=-1)
        revoked, revoked_key = self.package(status='revoked')
        live, live_key = self.package()
        cases = ((expired_key, LAPTOP_A, 'expired'), (revoked_key, LAPTOP_A, 'revoked'),
                 (access.generate_key(), LAPTOP_A, 'invalid'), ('not a key', LAPTOP_A, 'invalid'),
                 (live_key, 'short', 'invalid'), (live_key, '../etc/passwd/' + 'x' * 20, 'invalid'),
                 (live_key, None, 'invalid'))
        for key, laptop, reason in cases:
            with self.assertRaises(access.KeyRefused) as refused:
                self.redeem(key, laptop)
            self.assertEqual(refused.exception.reason, reason, (key, laptop))
        for package in (expired, revoked, live):
            self.assertEqual(self.fresh(package)['allocated_count'], 0)

    def test_a_test_package_cannot_be_used_on_the_production_database(self):
        package, key = self.package(environment='test')
        with self.assertRaises(access.KeyRefused) as refused:
            self.redeem(key, LAPTOP_A)
        self.assertEqual(refused.exception.reason, 'invalid')

    def test_if_another_laptop_ties_the_key_first_our_slot_is_given_back(self):
        package, key = self.package()
        collection_class = type(self.db.ls_vendor_packages)
        real_update_one = collection_class.update_one

        def lose_the_race(collection, query, update, *args, **kwargs):
            if query.get('key_device_hash', 'absent') is None and '$set' in update:
                return SimpleNamespace(modified_count=0)      # someone else got there first
            return real_update_one(collection, query, update, *args, **kwargs)

        with patch.object(collection_class, 'update_one', lose_the_race):
            with self.assertRaises(access.KeyRefused) as refused:
                self.redeem(key, LAPTOP_A)
        self.assertEqual(refused.exception.reason, 'other_laptop')
        self.assertEqual(self.fresh(package)['allocated_count'], 0)
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({'package_id': package['_id']}), 0)


class LicenseCheckTests(AccessBase):
    def check(self, key, laptop, when=NOW):
        return access.key_license_status(self.db, key, laptop, now=when)

    def test_valid_for_the_tied_laptop_with_everything_the_desktop_app_caches(self):
        package, key = self.package()
        self.redeem(key, LAPTOP_A)
        result = self.check(key.lower(), LAPTOP_A, NOW + dt.timedelta(days=1))
        self.assertTrue(result['valid'])
        self.assertEqual((result['tier'], result['devices_used'], result['max_devices']), ('basic', 1, 5))
        self.assertEqual(result['days_left'], 29)
        self.assertTrue(result['expires_at_utc'].endswith('+00:00'))
        self.assertTrue(result['server_time_utc'].endswith('+00:00'))
        self.assertEqual(result['expires_at'], (NOW + dt.timedelta(days=30)).strftime('%d %B %Y'))
        self.assertEqual(result['email'], '')                       # the buyer's email is never returned

    def test_not_valid_for_other_laptops_or_before_the_key_is_used(self):
        package, key = self.package()
        self.assertFalse(self.check(key, LAPTOP_A)['valid'])
        self.redeem(key, LAPTOP_A)
        self.assertFalse(self.check(key, LAPTOP_B)['valid'])
        self.assertFalse(self.check(key, '')['valid'])
        self.assertFalse(self.check(key, None)['valid'])

    def test_expiry_revocation_and_a_removed_slot_switch_the_laptop_off(self):
        package, key = self.package()
        self.redeem(key, LAPTOP_A)
        late = self.check(key, LAPTOP_A, NOW + dt.timedelta(days=31))
        self.assertFalse(late['valid'])
        self.assertEqual(late['error'], 'License expired')
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'status': 'revoked'}})
        self.assertFalse(self.check(key, LAPTOP_A)['valid'])
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'status': 'active'}})
        self.assertTrue(self.check(key, LAPTOP_A)['valid'])
        self.db.ls_vendor_allocations.delete_many({'package_id': package['_id']})
        self.assertFalse(self.check(key, LAPTOP_A)['valid'])

    def test_non_keys_are_left_to_the_older_licence_code(self):
        self.assertIsNone(access.key_license_status(self.db, 'LS_' + 'A' * 43, LAPTOP_A))
        self.assertIsNone(access.key_license_status(self.db, 'anything else', LAPTOP_A))
        self.assertEqual(self.check(access.generate_key(), LAPTOP_A), {'valid': False, 'tier': 'free'})


class ExpiredKeyOnTheSameLaptopTests(AccessBase):
    """The question: after the package's 30 days are over, is the SAME laptop with the SAME key refused?"""

    def test_the_same_laptop_and_the_same_key_work_up_to_the_last_second_and_are_refused_from_then_on(self):
        package, key = self.package(max_devices=5, days=30)         # bought at NOW, expires NOW + 30 days
        expiry = NOW + dt.timedelta(days=30)
        self.assertEqual(self.fresh(package)['expires_at'], expiry)
        self.redeem(key, LAPTOP_A)                                    # activated on day 0
        before = self.fresh(package)

        one_second_before = expiry - dt.timedelta(seconds=1)
        self.assertTrue(access.key_license_status(self.db, key, LAPTOP_A, now=one_second_before)['valid'])
        again = access.redeem_key(self.db, key, LAPTOP_A, now=one_second_before, transaction_runner=RUN_INLINE)
        self.assertFalse(again['new_slot'])                           # same laptop, still fine, no extra slot

        for label, moment in (('exactly at expiry', expiry),
                              ('one second after', expiry + dt.timedelta(seconds=1)),
                              ('day 31', NOW + dt.timedelta(days=31)),
                              ('a year later', NOW + dt.timedelta(days=365))):
            status = access.key_license_status(self.db, key, LAPTOP_A, now=moment)
            self.assertFalse(status['valid'], label)
            self.assertEqual(status['error'], 'License expired', label)
            for typed in (key, key.lower(), key.replace('-', ''), '  ' + key + '  '):   # however it is typed
                with self.assertRaises(access.KeyRefused, msg=label) as refused:
                    access.redeem_key(self.db, typed, LAPTOP_A, now=moment, transaction_runner=RUN_INLINE)
                self.assertEqual(refused.exception.reason, 'expired', label)

        after = self.fresh(package)                                   # refusing changed nothing
        self.assertEqual(after['allocated_count'], before['allocated_count'])
        self.assertEqual(after['key_device_hash'], before['key_device_hash'])
        self.assertEqual(after['expires_at'], before['expires_at'])   # and certainly did not extend the window

    def test_a_different_laptop_is_also_refused_after_expiry_and_told_it_is_expired(self):
        package, key = self.package(days=30)
        self.redeem(key, LAPTOP_A)
        during = NOW + dt.timedelta(days=10)
        with self.assertRaises(access.KeyRefused) as other:
            access.redeem_key(self.db, key, LAPTOP_B, now=during, transaction_runner=RUN_INLINE)
        self.assertEqual(other.exception.reason, 'other_laptop')       # the control: still inside the window
        late = NOW + dt.timedelta(days=31)
        with self.assertRaises(access.KeyRefused) as expired:
            access.redeem_key(self.db, key, LAPTOP_B, now=late, transaction_runner=RUN_INLINE)
        self.assertEqual(expired.exception.reason, 'expired')
        self.assertEqual(self.fresh(package)['allocated_count'], 1)

    def test_an_expired_key_is_refused_even_if_it_was_never_used(self):
        package, key = self.package(days=30)                           # never activated at all
        late = NOW + dt.timedelta(days=31)
        with self.assertRaises(access.KeyRefused) as unused:
            access.redeem_key(self.db, key, LAPTOP_A, now=late, transaction_runner=RUN_INLINE)
        self.assertEqual(unused.exception.reason, 'expired')
        self.assertEqual(self.fresh(package)['allocated_count'], 0)

class UnbindTests(AccessBase):
    """Owner-only: giving one laptop's slot back."""

    def setUp(self):
        super().setUp()
        self.db.ls_vendor_identities.insert_one({'_id': 'vendor-1', 'email': 'buyer@example.test',
                                                 'verified_at': NOW, 'created_at': NOW})

    def activate_by_qr(self, package, laptop):
        from laptopseal_vendor import approve_challenge, create_challenge
        challenge = create_challenge(self.db, laptop, now=NOW)
        approve_challenge(self.db, challenge['challenge_id'], challenge['qr_secret'], 'vendor-1',
                          package['_id'], now=NOW, transaction_runner=RUN_INLINE)
        return challenge

    def allocation_for(self, package, laptop):
        from laptopseal_vendor import device_digest
        return self.db.ls_vendor_allocations.find_one(
            {'package_id': package['_id'], 'device_hash': device_digest(laptop)})

    def unbind(self, package, allocation, **kwargs):
        return access.unbind_allocation(self.db, package['_id'], allocation['_id'], now=NOW,
                                        transaction_runner=RUN_INLINE, **kwargs)

    def test_it_frees_the_slot_removes_the_laptop_and_writes_an_audit_line(self):
        package, key = self.package(max_devices=3)
        self.activate_by_qr(package, LAPTOP_A)
        allocation = self.allocation_for(package, LAPTOP_A)
        result = self.unbind(package, allocation)
        self.assertEqual(result['remaining_slots'], 3)
        self.assertFalse(result['key_released'])
        self.assertEqual(self.fresh(package)['allocated_count'], 0)
        self.assertIsNone(self.allocation_for(package, LAPTOP_A))
        entry = self.db.ls_license_audit.find_one({'event': 'vendor_device_unbound'})
        self.assertEqual(entry['package_id'], package['_id'])
        self.assertEqual(len(entry['device_hint']), 10)
        self.assertNotIn(allocation['device_hash'], repr(entry))        # only a short hint is recorded

    def test_slot_numbers_stay_gap_free_so_the_next_activation_cannot_clash(self):
        package, key = self.package(max_devices=3)
        for laptop in (LAPTOP_A, LAPTOP_B, LAPTOP_C):
            self.activate_by_qr(package, laptop)
        first = self.allocation_for(package, LAPTOP_A)
        self.assertEqual(first['slot'], 1)
        self.unbind(package, first)                                      # the gap is slot 1
        slots = sorted(a['slot'] for a in self.db.ls_vendor_allocations.find({'package_id': package['_id']}))
        self.assertEqual(slots, [1, 2])
        self.assertEqual(self.fresh(package)['allocated_count'], 2)
        self.activate_by_qr(package, 'd' * 32)                           # a replacement laptop
        slots = sorted(a['slot'] for a in self.db.ls_vendor_allocations.find({'package_id': package['_id']}))
        self.assertEqual(slots, [1, 2, 3])
        self.assertEqual(self.fresh(package)['allocated_count'], 3)

    def test_unbinding_the_last_slot_needs_no_renumbering(self):
        package, key = self.package(max_devices=3)
        for laptop in (LAPTOP_A, LAPTOP_B):
            self.activate_by_qr(package, laptop)
        self.unbind(package, self.allocation_for(package, LAPTOP_B))
        self.assertEqual([a['slot'] for a in self.db.ls_vendor_allocations.find({'package_id': package['_id']})], [1])

    def test_unbinding_the_laptop_the_key_is_tied_to_releases_the_key(self):
        package, key = self.package(max_devices=2)
        self.redeem(key, LAPTOP_A)
        self.assertTrue(access.key_license_status(self.db, key, LAPTOP_A, now=NOW)['valid'])
        result = self.unbind(package, self.allocation_for(package, LAPTOP_A))
        self.assertTrue(result['key_released'])
        self.assertIsNone(self.fresh(package)['key_device_hash'])
        self.assertFalse(access.key_license_status(self.db, key, LAPTOP_A, now=NOW)['valid'])   # old laptop is off
        self.assertTrue(self.redeem(key, LAPTOP_B)['new_slot'])                                  # replacement works
        self.assertEqual(self.fresh(package)['allocated_count'], 1)
        with self.assertRaises(access.KeyRefused):
            self.redeem(key, LAPTOP_A)                                  # the old fingerprint is now "another laptop"

    def test_unbinding_a_different_laptop_leaves_the_key_tie_alone(self):
        package, key = self.package(max_devices=3)
        self.redeem(key, LAPTOP_A)
        self.activate_by_qr(package, LAPTOP_B)
        result = self.unbind(package, self.allocation_for(package, LAPTOP_B))
        self.assertFalse(result['key_released'])
        self.assertTrue(access.key_license_status(self.db, key, LAPTOP_A, now=NOW)['valid'])

    def test_the_removed_laptops_signed_proof_fails_its_next_online_check(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from laptopseal_vendor import (VendorLicenseError, refresh_signed_entitlement,
                                       signed_entitlement)
        package, key = self.package(max_devices=2)
        challenge = self.activate_by_qr(package, LAPTOP_A)
        signer = Ed25519PrivateKey.generate()
        proof = signed_entitlement(self.db, challenge['challenge_id'], challenge['poll_secret'], signer, now=NOW)
        self.assertTrue(refresh_signed_entitlement(self.db, proof, LAPTOP_A, signer, now=NOW))
        self.unbind(package, self.allocation_for(package, LAPTOP_A))
        with self.assertRaises(VendorLicenseError):
            refresh_signed_entitlement(self.db, proof, LAPTOP_A, signer, now=NOW)

    def test_unknown_or_mismatched_ids_change_nothing_and_a_second_unbind_is_refused(self):
        package, key = self.package(max_devices=2)
        other, _ = self.package(max_devices=2)
        self.activate_by_qr(package, LAPTOP_A)
        allocation = self.allocation_for(package, LAPTOP_A)
        for package_id, allocation_id in (('nope', allocation['_id']), (package['_id'], 'nope'),
                                          (other['_id'], allocation['_id'])):
            with self.assertRaises(access.UnbindError):
                access.unbind_allocation(self.db, package_id, allocation_id, now=NOW,
                                         transaction_runner=RUN_INLINE)
        self.assertEqual(self.fresh(package)['allocated_count'], 1)
        self.unbind(package, allocation)
        with self.assertRaises(access.UnbindError):
            self.unbind(package, allocation)
        self.assertEqual(self.fresh(package)['allocated_count'], 0)       # never goes negative
        self.assertEqual(self.db.ls_license_audit.count_documents({'event': 'vendor_device_unbound'}), 1)

    def test_the_owner_view_never_shows_the_key_the_link_or_a_full_fingerprint(self):
        package, key = self.package(max_devices=2)
        self.redeem(key, LAPTOP_A)
        view = access.admin_package_view(self.db, self.fresh(package))
        text = repr(view)
        full = self.allocation_for(package, LAPTOP_A)['device_hash']
        for secret in (key, access.canonical_key(key), self.fresh(package)['key_hash'],
                       self.fresh(package)['key_encrypted'], full):
            self.assertNotIn(secret, text)
        self.assertEqual(view['allocations'][0]['device_hint'], full[:10])
        self.assertEqual(view['key_tied_to'], full[:10])
        self.assertTrue(view['has_key'])
        self.assertEqual(view['email'], 'buyer@example.test')
        self.assertEqual((view['allocated_count'], view['max_devices']), (1, 2))


if __name__ == '__main__':
    unittest.main()
