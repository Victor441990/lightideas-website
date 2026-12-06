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

# The real current time: the in-memory database drops expired activation challenges using the real clock,
# so a fixed date goes stale (it broke the unbind tests once the real date passed it).
NOW = dt.datetime.utcnow().replace(microsecond=0)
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


class OverviewTests(AccessBase):
    """Owner-only overview of every vendor package."""

    def make(self, email, plan, max_devices, amount, *, days=30, status='active', environment='production',
             source='paystack_verified', used=0, key=True, link=True, tied=False, delivery='sent',
             emailed=None, opened=0):
        identity = self.db.ls_vendor_identities.find_one({'email': email})
        if not identity:
            identity = {'_id': uuid.uuid4().hex, 'email': email, 'created_at': NOW}
            self.db.ls_vendor_identities.insert_one(identity)
        doc = {'_id': uuid.uuid4().hex, 'vendor_id': identity['_id'], 'plan_id': plan, 'amount_kobo': amount,
               'currency': 'NGN', 'max_devices': max_devices, 'allocated_count': used, 'issued_at': NOW,
               'expires_at': NOW + dt.timedelta(days=days), 'source': source, 'environment': environment,
               'status': status, 'delivery_status': delivery,
               'purchase_reference': 'LSV_' + uuid.uuid4().hex[:10]}
        if key:
            doc.update(access.new_key_fields(self.cipher))
            if tied:
                doc['key_device_hash'] = 'f' * 64
        if link:
            doc.update(access.new_link_fields(self.cipher))
        if emailed:
            doc['access_emailed_at'] = NOW
            doc['access_email_count'] = emailed
        self.db.ls_vendor_packages.insert_one(doc)
        for _ in range(opened):
            self.db.ls_license_audit.insert_one({'event': 'vendor_link_exchanged', 'package_id': doc['_id']})
        return doc

    def populate(self):
        p = {}
        p['sent'] = self.make('buyer1@example.test', 'basic', 5, 800000, used=2, tied=True, emailed=2, opened=3)
        p['unused'] = self.make('buyer2@example.test', 'single', 1, 200000)
        p['expired'] = self.make('buyer3@example.test', 'business', 20, 3000000, days=-1, tied=True, emailed=1)
        p['revoked'] = self.make('buyer4@example.test', 'unlimited', 200, 6000000, status='revoked')
        p['old'] = self.make('buyer5@example.test', 'single', 1, 200000, key=False, link=False)
        p['owner'] = self.make('owner@example.test', 'unlimited', 200, 0, days=3650, source='owner_issued',
                               key=False, link=False, delivery='not_applicable', used=1)
        p['test'] = self.make('tester@example.test', 'basic', 5, 800000, environment='test',
                              delivery='skipped_test', used=3)
        return p

    def overview(self):
        return access.admin_overview(self.db, now=NOW + dt.timedelta(hours=1))

    def row(self, overview, package):
        return next(r for r in overview['packages'] if r['id'] == package['_id'])

    def test_totals_count_every_package_and_split_live_from_test(self):
        self.populate()
        s = self.overview()['summary']
        self.assertEqual((s['total'], s['live'], s['test']), (7, 6, 1))
        self.assertEqual((s['active'], s['expired'], s['revoked']), (5, 1, 1))
        # active packages: Basic 5, Single 1, old Single 1, owner 200, test Basic 5 | used: 2 + 0 + 0 + 1 + 3
        self.assertEqual((s['slots_used'], s['slots_total']), (6, 5 + 1 + 1 + 200 + 5))
        self.assertEqual(s['links_opened'], 3)

    def test_live_revenue_counts_only_real_payments_not_owner_or_test_packages(self):
        self.populate()
        self.assertEqual(self.overview()['summary']['live_revenue_naira'], 8000 + 2000 + 30000 + 60000 + 2000)

    def test_key_counts_are_for_live_packages_only(self):
        self.populate()
        s = self.overview()['summary']
        self.assertEqual((s['keys_tied'], s['keys_unused'], s['no_key_yet']), (2, 2, 2))

    def test_each_row_says_who_what_how_many_and_whether_it_is_active(self):
        p = self.populate()
        ov = self.overview()
        sent = self.row(ov, p['sent'])
        self.assertEqual((sent['email'], sent['plan_id'], sent['price_naira']), ('buyer1@example.test', 'basic', 8000))
        self.assertEqual((sent['allocated_count'], sent['max_devices'], sent['state']), (2, 5, 'active'))
        self.assertEqual(sent['days_left'], 29)
        self.assertEqual(self.row(ov, p['expired'])['state'], 'expired')
        self.assertEqual(self.row(ov, p['expired'])['days_left'], 0)
        self.assertEqual(self.row(ov, p['revoked'])['state'], 'revoked')

    def test_key_link_and_email_states_are_plain_and_accurate(self):
        p = self.populate()
        ov = self.overview()
        sent, unused = self.row(ov, p['sent']), self.row(ov, p['unused'])
        self.assertEqual((sent['key'], sent['link'], sent['link_opened']), ('tied', 'created', 3))
        self.assertEqual((sent['email_code'], sent['email_label']), ('sent', 'Sent 2x'))
        self.assertEqual((unused['key'], unused['link']), ('unused', 'created'))
        self.assertEqual(unused['email_code'], 'not_emailed')           # created, but no key email went out yet
        old = self.row(ov, p['old'])
        self.assertEqual((old['key'], old['link'], old['email_code']), ('none', 'none', 'old_email_only'))
        self.assertIn('Resend', old['email_label'])
        self.assertEqual(self.row(ov, p['owner'])['email_code'], 'owner')
        self.assertEqual(self.row(ov, p['test'])['email_code'], 'test_mode')
        self.assertEqual(self.row(ov, p['test'])['environment'], 'test')

    def test_a_failed_send_shows_as_not_sent_yet(self):
        package = self.make('late@example.test', 'basic', 5, 800000, delivery='pending')
        self.assertEqual(access.access_email_state(package)[0], 'pending')
        fresh = access.admin_overview(self.db, now=NOW)
        self.assertEqual(self.row(fresh, package)['email_code'], 'pending')

    def test_it_never_contains_a_key_a_link_a_hash_or_an_encrypted_copy(self):
        p = self.populate()
        text = repr(self.overview())
        for package in p.values():
            stored = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
            for field in ('key_hash', 'key_encrypted', 'link_hash', 'link_encrypted', 'key_device_hash'):
                if stored.get(field):
                    self.assertNotIn(stored[field], text, field)
            key = access.reveal_key(stored, self.cipher)
            token = access.reveal_link_token(stored, self.cipher)
            if key:
                self.assertNotIn(key, text)
            if token:
                self.assertNotIn(token, text)

    def test_an_empty_system_and_a_package_without_a_known_buyer_do_not_break_it(self):
        empty = access.admin_overview(self.db, now=NOW)
        self.assertEqual(empty['packages'], [])
        self.assertEqual(empty['summary']['total'], 0)
        orphan = self.make('gone@example.test', 'single', 1, 200000)
        self.db.ls_vendor_identities.delete_many({})
        row = self.row(access.admin_overview(self.db, now=NOW), orphan)
        self.assertEqual(row['email'], '')

    def test_newest_first_and_the_list_is_capped(self):
        for n in range(5):
            doc = self.make('buyer%d@example.test' % n, 'single', 1, 200000)
            self.db.ls_vendor_packages.update_one(
                {'_id': doc['_id']}, {'$set': {'issued_at': NOW + dt.timedelta(minutes=n)}})
        ordered = access.admin_overview(self.db, now=NOW, limit=3)
        self.assertEqual(len(ordered['packages']), 3)
        issued = [r['issued_at'] for r in ordered['packages']]
        self.assertEqual(issued, sorted(issued, reverse=True))


class RegenerateTests(AccessBase):
    """Owner-only: make a new key and/or link, so a leaked one stops working."""

    def setUp(self):
        super().setUp()
        self.db.ls_vendor_identities.insert_one({'_id': 'vendor-1', 'email': 'buyer@example.test',
                                                 'verified_at': NOW, 'created_at': NOW})

    def with_link(self, **kwargs):
        package, key = self.package(**kwargs)
        fields = access.new_link_fields(self.cipher)
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': fields})
        package = self.fresh(package)
        return package, key, access.reveal_link_token(package, self.cipher)

    def regenerate(self, package, **kwargs):
        return access.regenerate_access(self.db, package['_id'], cipher=self.cipher, now=NOW,
                                        transaction_runner=RUN_INLINE, **kwargs)

    # -- the key ----------------------------------------------------------------------------

    def test_a_new_key_replaces_the_old_one_which_stops_working_everywhere(self):
        package, old_key, _ = self.with_link()
        self.redeem(old_key, LAPTOP_A)                                   # the laptop that used the old key
        self.assertTrue(access.key_license_status(self.db, old_key, LAPTOP_A, now=NOW)['valid'])
        result = self.regenerate(package, key=True)
        self.assertEqual((result['key'], result['link']), (True, False))
        new_key = access.reveal_key(self.fresh(package), self.cipher)
        self.assertNotEqual(new_key, old_key)
        with self.assertRaises(access.KeyRefused) as refused:
            self.redeem(old_key, LAPTOP_B)
        self.assertEqual(refused.exception.reason, 'invalid')
        self.assertFalse(access.key_license_status(self.db, old_key, LAPTOP_A, now=NOW)['valid'])   # switched off
        self.assertEqual(self.redeem(new_key, LAPTOP_A)['package']['_id'], package['_id'])         # the new one works

    def test_the_new_key_starts_untied_and_the_same_laptop_does_not_take_a_second_slot(self):
        package, old_key, _ = self.with_link()
        self.redeem(old_key, LAPTOP_A)
        self.assertIsNotNone(self.fresh(package)['key_device_hash'])
        self.regenerate(package, key=True)
        after = self.fresh(package)
        self.assertEqual((after['key_device_hash'], after['key_bound_at'], after['allocated_count']), (None, None, 1))
        again = self.redeem(access.reveal_key(after, self.cipher), LAPTOP_A)
        self.assertFalse(again['new_slot'])                              # same laptop, same slot
        self.assertEqual(self.fresh(package)['allocated_count'], 1)
        self.assertIsNotNone(self.fresh(package)['key_device_hash'])

    def test_regenerating_a_key_leaves_the_link_and_every_laptop_slot_alone(self):
        package, old_key, token = self.with_link()
        self.redeem(old_key, LAPTOP_A)
        slots = list(self.db.ls_vendor_allocations.find({'package_id': package['_id']}))
        before = self.fresh(package)
        self.regenerate(package, key=True)
        after = self.fresh(package)
        self.assertEqual((after['link_hash'], after['link_encrypted']), (before['link_hash'], before['link_encrypted']))
        self.assertIsNotNone(access.package_for_link(self.db, token, now=NOW))             # the old link still works
        self.assertEqual(list(self.db.ls_vendor_allocations.find({'package_id': package['_id']})), slots)
        self.assertEqual((after['expires_at'], after['plan_id'], after['max_devices']),
                         (before['expires_at'], before['plan_id'], before['max_devices']))

    # -- the link ---------------------------------------------------------------------------

    def test_a_new_link_replaces_the_old_one_and_leaves_the_key_alone(self):
        package, key, old_token = self.with_link()
        before = self.fresh(package)
        result = self.regenerate(package, link=True)
        self.assertEqual((result['key'], result['link']), (False, True))
        after = self.fresh(package)
        self.assertIsNone(access.package_for_link(self.db, old_token, now=NOW))           # the leaked link is dead
        new_token = access.reveal_link_token(after, self.cipher)
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(access.package_for_link(self.db, new_token, now=NOW)['_id'], package['_id'])
        self.assertEqual((after['key_hash'], after['key_encrypted']), (before['key_hash'], before['key_encrypted']))
        self.assertEqual(access.reveal_key(after, self.cipher), key)                       # same key still shown/usable

    def test_a_new_link_ends_phone_sign_ins_made_with_the_old_one_and_nothing_else(self):
        from laptopseal_vendor_auth import create_vendor_session, get_vendor_session
        package, _, _ = self.with_link()
        other, _, _ = self.with_link()
        scoped, _ = create_vendor_session(self.db, 'vendor-1', package_scope=package['_id'], now=NOW)
        scoped_two, _ = create_vendor_session(self.db, 'vendor-1', package_scope=package['_id'], now=NOW)
        other_scoped, _ = create_vendor_session(self.db, 'vendor-1', package_scope=other['_id'], now=NOW)
        normal, _ = create_vendor_session(self.db, 'vendor-1', now=NOW)                    # the buyer's normal sign-in
        result = self.regenerate(package, link=True)
        self.assertEqual(result['sessions_revoked'], 2)
        self.assertIsNone(get_vendor_session(self.db, scoped, now=NOW))
        self.assertIsNone(get_vendor_session(self.db, scoped_two, now=NOW))
        self.assertIsNotNone(get_vendor_session(self.db, other_scoped, now=NOW))           # another package: untouched
        self.assertIsNotNone(get_vendor_session(self.db, normal, now=NOW))                 # not a link session: untouched

    def test_a_new_key_alone_does_not_end_any_sign_in(self):
        from laptopseal_vendor_auth import create_vendor_session, get_vendor_session
        package, _, _ = self.with_link()
        scoped, _ = create_vendor_session(self.db, 'vendor-1', package_scope=package['_id'], now=NOW)
        self.assertEqual(self.regenerate(package, key=True)['sessions_revoked'], 0)
        self.assertIsNotNone(get_vendor_session(self.db, scoped, now=NOW))

    def test_both_at_once(self):
        package, old_key, old_token = self.with_link()
        result = self.regenerate(package, key=True, link=True)
        self.assertEqual((result['key'], result['link']), (True, True))
        after = self.fresh(package)
        self.assertNotEqual(access.reveal_key(after, self.cipher), old_key)
        self.assertNotEqual(access.reveal_link_token(after, self.cipher), old_token)
        self.assertIsNone(access.package_for_link(self.db, old_token, now=NOW))

    # -- what it records, refuses and never reveals -------------------------------------------------

    def test_the_package_is_marked_not_emailed_because_the_buyer_has_not_been_sent_the_new_ones(self):
        package, _, _ = self.with_link(delivery_status='sent', access_emailed_at=NOW, access_email_count=3)
        self.assertEqual(access.access_email_state(self.fresh(package))[0], 'sent')
        self.regenerate(package, key=True)
        after = self.fresh(package)
        self.assertNotIn('access_emailed_at', after)
        self.assertNotIn('access_email_count', after)
        self.assertEqual(access.access_email_state(after)[0], 'not_emailed')

    def test_it_refuses_unknown_expired_and_revoked_packages_and_changes_nothing(self):
        with self.assertRaises(access.RegenerateError) as unknown:
            access.regenerate_access(self.db, 'no-such-package', key=True, cipher=self.cipher, now=NOW,
                                     transaction_runner=RUN_INLINE)
        self.assertEqual(unknown.exception.reason, 'not_found')
        for label, extra in (('revoked', {'status': 'revoked'}), ('expired', {'days': -1})):
            package, key, token = self.with_link(**extra)
            before = self.fresh(package)
            with self.assertRaises(access.RegenerateError) as refused:
                self.regenerate(package, key=True, link=True)
            self.assertEqual(refused.exception.reason, 'inactive', label)
            self.assertEqual(self.fresh(package), before, label)
        self.assertEqual(self.db.ls_license_audit.count_documents({'event': 'vendor_access_regenerated'}), 0)

    def test_it_needs_something_to_renew_and_the_secure_delivery_setting(self):
        package, _, _ = self.with_link()
        with self.assertRaises(ValueError):
            self.regenerate(package)
        with self.assertRaises(RuntimeError):
            access.regenerate_access(self.db, package['_id'], key=True, cipher=None, now=NOW, transaction_runner=RUN_INLINE)

    def test_the_audit_line_records_what_happened_without_any_secret(self):
        package, old_key, old_token = self.with_link()
        before = self.fresh(package)
        result = self.regenerate(package, key=True, link=True)
        line = self.db.ls_license_audit.find_one({'event': 'vendor_access_regenerated'})
        self.assertEqual((line['package_id'], line['key'], line['link'], line['actor']),
                         (package['_id'], True, True, 'authenticated_admin'))
        self.assertEqual(line['old_key_hint'], before['key_hash'][:10])
        text = repr(line) + repr(result)
        after = self.fresh(package)
        for secret in (old_key, old_token, access.reveal_key(after, self.cipher), access.reveal_link_token(after, self.cipher),
                       before['key_hash'], before['link_hash'], after['key_hash'], after['link_hash'],
                       before['key_encrypted'], after['key_encrypted']):
            self.assertNotIn(secret, text)

    def test_other_packages_are_never_touched(self):
        package, _, _ = self.with_link()
        other, other_key, other_token = self.with_link()
        before = self.fresh(other)
        self.regenerate(package, key=True, link=True)
        self.assertEqual(self.fresh(other), before)
        self.assertEqual(access.reveal_key(self.fresh(other), self.cipher), other_key)

    def test_the_new_key_and_link_cannot_collide_with_an_existing_one(self):
        # The database refuses a duplicate hash; many renewals must all succeed regardless.
        package, _, _ = self.with_link()
        seen = set()
        for _ in range(25):
            self.regenerate(package, key=True, link=True)
            fresh = self.fresh(package)
            seen.add((fresh['key_hash'], fresh['link_hash']))
        self.assertEqual(len(seen), 25)


if __name__ == '__main__':
    unittest.main()
