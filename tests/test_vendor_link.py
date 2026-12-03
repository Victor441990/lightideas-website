"""Activation LINK: token handling and the package-scoped portal session it opens.

In-memory database, made-up secrets, a bare Flask app carrying only the vendor blueprint."""

import datetime as dt
import os
import sys
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import mongomock
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import laptopseal_vendor_access as access  # noqa: E402
from laptopseal_vendor import ensure_vendor_indexes, utcnow  # noqa: E402
from laptopseal_vendor_api import COOKIE, PREFIX, register_vendor_api  # noqa: E402
from laptopseal_vendor_auth import ensure_vendor_auth_indexes  # noqa: E402

NOW = dt.datetime(2026, 12, 4, 12, 0)
DEVICES = [('%02x' % n) * 16 for n in range(1, 8)]


class LinkBase(unittest.TestCase):
    environment = 'test'

    def setUp(self):
        self.env = patch.dict(os.environ, {
            'LAPTOPSEAL_TEST_MODE': '1', 'MONGO_DB_NAME': 'laptopseal_test',
            'LAPTOPSEAL_LICENSE_PEPPER': 'synthetic-link-test-pepper-long-enough',
            'LAPTOPSEAL_DELIVERY_KEY': Fernet.generate_key().decode()})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = mongomock.MongoClient()['laptopseal_test']
        ensure_vendor_indexes(self.db)
        ensure_vendor_auth_indexes(self.db)
        self.cipher = access.cipher_from_env()
        self.lock = threading.RLock()
        app = Flask(__name__)
        app.config['TESTING'] = True

        def transaction(callback):
            with self.lock:
                return callback(None)

        register_vendor_api(app, lambda: self.db, lambda *args: False,
                            deliver_code=lambda email, code: True,
                            signing_key_loader=lambda: Ed25519PrivateKey.generate(),
                            transaction_runner=transaction)
        self.client = app.test_client()

    def vendor(self, email='buyer@example.test', verified=False):
        doc = {'_id': uuid.uuid4().hex, 'email': email, 'created_at': NOW}
        if verified:
            doc['verified_at'] = NOW
        self.db.ls_vendor_identities.insert_one(doc)
        return doc

    def package(self, vendor, max_devices=5, days=30, status='active', plan='basic'):
        now = utcnow().replace(tzinfo=None)
        doc = {'_id': uuid.uuid4().hex, 'vendor_id': vendor['_id'], 'plan_id': plan,
               'amount_kobo': 800000, 'currency': 'NGN', 'max_devices': max_devices,
               'allocated_count': 0, 'issued_at': now, 'expires_at': now + dt.timedelta(days=days),
               'purchase_reference': 'LSV_ref_' + uuid.uuid4().hex[:8], 'environment': self.environment,
               'status': status, 'source': 'paystack_verified'}
        doc.update(access.new_access_fields(self.cipher))
        self.db.ls_vendor_packages.insert_one(doc)
        return doc, access.reveal_link_token(doc, self.cipher)

    def exchange(self, token, client=None, **kwargs):
        return (client or self.client).post(PREFIX + '/link/exchange', json={'token': token}, **kwargs)


class LinkTokenTests(LinkBase):
    def test_tokens_are_long_random_and_the_address_keeps_them_after_the_hash_sign(self):
        tokens = {access.generate_link_token() for _ in range(200)}
        self.assertEqual(len(tokens), 200)
        for token in tokens:
            self.assertTrue(access.valid_link_token(token))
            self.assertEqual(len(token), 43)                       # 256 bits, URL safe
        url = access.link_url(next(iter(tokens)), 'https://example.test/')
        self.assertTrue(url.startswith('https://example.test/laptopseal/vendor/link#t='))
        self.assertEqual(url.count('?'), 0)                        # never in the query string
        for bad in (None, 12, '', 'short', 'x' * 42, 'x' * 44, 'x' * 42 + '!', ' ' + 'x' * 43):
            self.assertFalse(access.valid_link_token(bad), bad)

    def test_only_a_hash_and_an_encrypted_copy_are_stored_and_the_same_link_can_be_shown_again(self):
        package, token = self.package(self.vendor())
        stored = repr(self.db.ls_vendor_packages.find_one({'_id': package['_id']}))
        self.assertNotIn(token, stored)
        self.assertEqual(package['link_hash'], access.link_hash(token))
        self.assertEqual(access.reveal_link_token(package, self.cipher), token)
        self.assertIsNone(access.reveal_link_token(package, Fernet(Fernet.generate_key())))
        self.assertNotEqual(access.link_hash(token), access.key_hash(access.generate_key()))

    def test_two_packages_never_share_a_token_and_the_hash_index_enforces_it(self):
        first, token_a = self.package(self.vendor('a@example.test'))
        second, token_b = self.package(self.vendor('b@example.test'))
        self.assertNotEqual(token_a, token_b)
        clone = dict(first, _id=uuid.uuid4().hex, purchase_reference='LSV_other_000002',
                     key_hash='different-key-hash')
        with self.assertRaises(Exception):
            self.db.ls_vendor_packages.insert_one(clone)
        self.assertIn('vendor_link_unique', self.db.ls_vendor_packages.index_information())

    def test_a_link_finds_only_its_own_package_while_that_package_is_usable(self):
        vendor = self.vendor()
        package, token = self.package(vendor)
        other, other_token = self.package(vendor)
        self.assertEqual(access.package_for_link(self.db, token)['_id'], package['_id'])
        self.assertEqual(access.package_for_link(self.db, other_token)['_id'], other['_id'])
        expired, expired_token = self.package(vendor, days=-1)
        revoked, revoked_token = self.package(vendor, status='revoked')
        for bad in (expired_token, revoked_token, access.generate_link_token(), 'nonsense', None):
            self.assertIsNone(access.package_for_link(self.db, bad), bad)

    def test_the_30_day_window_is_the_package_window(self):
        package, token = self.package(self.vendor(), days=30)
        self.assertIsNotNone(access.package_for_link(self.db, token))
        self.assertIsNone(access.package_for_link(self.db, token, now=utcnow() + dt.timedelta(days=31)))

    def test_older_packages_get_a_key_and_a_link_once_and_keep_them(self):
        vendor = self.vendor()
        package, token = self.package(vendor)
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$unset': {
            'key_hash': '', 'key_encrypted': '', 'link_hash': '', 'link_encrypted': ''}})
        old = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        key, link = access.ensure_access(self.db, old, self.cipher)
        self.assertTrue(access.looks_like_key(key))
        self.assertTrue(access.valid_link_token(link))
        again = access.ensure_access(self.db, self.db.ls_vendor_packages.find_one({'_id': package['_id']}),
                                     self.cipher)
        self.assertEqual(again, (key, link))                       # never replaced
        only_key = self.db.ls_vendor_packages.find_one({'_id': package['_id']})
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$unset': {
            'link_hash': '', 'link_encrypted': ''}})
        key2, link2 = access.ensure_access(self.db, self.db.ls_vendor_packages.find_one(
            {'_id': package['_id']}), self.cipher)
        self.assertEqual(key2, key)                                # the key stays
        self.assertTrue(access.valid_link_token(link2))            # only the missing link is made


class LinkSessionTests(LinkBase):
    def test_exchange_opens_a_session_scoped_to_that_one_package(self):
        vendor = self.vendor()
        package, token = self.package(vendor)
        result = self.exchange(token)
        self.assertEqual(result.status_code, 200, result.json)
        self.assertTrue(result.json['authenticated'])
        self.assertTrue(result.json['scoped'])
        self.assertEqual(result.json['package_id'], package['_id'])
        self.assertGreaterEqual(len(result.json['csrf_token']), 32)
        self.assertNotIn(token, result.get_data(as_text=True))     # the token is never echoed back
        self.assertNotIn('buyer@example.test', result.get_data(as_text=True))
        session = self.db.ls_vendor_sessions.find_one({})
        self.assertEqual(session['package_scope'], package['_id'])
        self.assertEqual(session['vendor_id'], vendor['_id'])

    def test_the_cookie_is_http_only_lax_limited_to_the_api_and_secure_off_localhost(self):
        package, token = self.package(self.vendor())
        local = self.exchange(token)
        cookie = local.headers['Set-Cookie']
        for part in ('ls_vendor_session=', 'HttpOnly', 'SameSite=Lax', 'Path=' + PREFIX):
            self.assertIn(part, cookie)
        self.assertNotIn('Secure', cookie)                         # plain http on localhost only
        remote = self.exchange(token, base_url='https://shop.example.test')
        self.assertIn('Secure', remote.headers['Set-Cookie'])

    def test_a_link_session_sees_only_its_package_even_if_the_vendor_has_others(self):
        vendor = self.vendor()
        mine, token = self.package(vendor)
        other, _ = self.package(vendor)
        self.assertEqual(self.exchange(token).status_code, 200)
        listing = self.client.get(PREFIX + '/packages')
        self.assertEqual([p['id'] for p in listing.json['packages']], [mine['_id']])
        self.assertEqual(self.client.get(PREFIX + '/packages/' + mine['_id']).status_code, 200)
        self.assertEqual(self.client.get(PREFIX + '/packages/' + other['_id']).status_code, 404)
        status = self.client.get(PREFIX + '/session')
        self.assertTrue(status.json['scoped'])
        self.assertEqual(status.json['package_id'], mine['_id'])

    def activate_through_the_phone(self, csrf, package_id, device):
        self.db.ls_vendor_auth_counters.delete_many({})     # skip the real 5-second pause between QR codes
        created = self.client.post(PREFIX + '/challenges', json={'hardware_id': device}).json
        return self.client.post(
            PREFIX + '/challenges/' + created['challenge_id'] + '/approve',
            json={'qr_secret': created['qr']['qr_secret'], 'package_id': package_id},
            headers={'X-LaptopSeal-CSRF': csrf})

    def test_the_link_can_approve_laptops_for_its_own_package_up_to_its_limit(self):
        vendor = self.vendor()
        package, token = self.package(vendor, max_devices=2)
        csrf = self.exchange(token).json['csrf_token']
        self.assertEqual(self.activate_through_the_phone(csrf, package['_id'], DEVICES[0]).status_code, 200)
        self.assertEqual(self.activate_through_the_phone(csrf, package['_id'], DEVICES[1]).status_code, 200)
        self.assertEqual(self.activate_through_the_phone(csrf, package['_id'], DEVICES[2]).status_code, 409)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': package['_id']})['allocated_count'], 2)
        self.assertEqual(self.client.get(PREFIX + '/packages').json['packages'][0]['remaining_slots'], 0)

    def test_the_link_cannot_approve_into_another_package_of_the_same_vendor(self):
        vendor = self.vendor()
        mine, token = self.package(vendor)
        other, _ = self.package(vendor)
        csrf = self.exchange(token).json['csrf_token']
        refused = self.activate_through_the_phone(csrf, other['_id'], DEVICES[0])
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.db.ls_vendor_packages.find_one({'_id': other['_id']})['allocated_count'], 0)
        self.assertEqual(self.db.ls_vendor_allocations.count_documents({}), 0)

    def test_approving_still_needs_the_session_token_so_the_bare_link_alone_does_nothing(self):
        vendor = self.vendor()
        package, token = self.package(vendor)
        created = self.client.post(PREFIX + '/challenges', json={'hardware_id': DEVICES[0]}).json
        body = {'qr_secret': created['qr']['qr_secret'], 'package_id': package['_id']}
        path = PREFIX + '/challenges/' + created['challenge_id'] + '/approve'
        self.assertEqual(self.client.post(path, json=body).status_code, 401)        # no session yet
        csrf = self.exchange(token).json['csrf_token']
        self.assertEqual(self.client.post(path, json=body).status_code, 403)        # no CSRF header
        self.assertEqual(self.client.post(path, json=body,
                                          headers={'X-LaptopSeal-CSRF': csrf}).status_code, 200)

    def test_exchange_marks_a_never_signed_in_identity_verified_but_leaves_a_verified_one_alone(self):
        fresh = self.vendor('fresh@example.test')
        package, token = self.package(fresh)
        self.exchange(token)
        identity = self.db.ls_vendor_identities.find_one({'_id': fresh['_id']})
        self.assertIn('verified_at', identity)
        self.assertEqual(identity['verified_via'], 'activation_link')
        old = self.vendor('old@example.test', verified=True)
        package2, token2 = self.package(old)
        self.exchange(token2)
        self.assertEqual(self.db.ls_vendor_identities.find_one({'_id': old['_id']})['verified_at'], NOW)
        self.assertNotIn('verified_via', self.db.ls_vendor_identities.find_one({'_id': old['_id']}))

    def test_unknown_expired_revoked_and_malformed_links_all_look_the_same(self):
        vendor = self.vendor()
        _, expired = self.package(vendor, days=-1)
        _, revoked = self.package(vendor, status='revoked')
        answers = set()
        for bad in (access.generate_link_token(), expired, revoked, 'short', '', None, 12345,
                    'x' * 43 + 'x', {'a': 1}):
            result = self.exchange(bad)
            self.assertEqual(result.status_code, 404, bad)
            self.assertNotIn('Set-Cookie', result.headers)
            answers.add(result.get_data(as_text=True))
        self.assertEqual(len(answers), 1)
        self.assertEqual(self.db.ls_vendor_sessions.count_documents({}), 0)

    def test_only_a_same_origin_json_post_is_accepted(self):
        package, token = self.package(self.vendor())
        self.assertEqual(self.client.get(PREFIX + '/link/exchange').status_code, 405)
        self.assertEqual(self.client.post(PREFIX + '/link/exchange', data='token=' + token).status_code, 400)
        cross = self.exchange(token, headers={'Origin': 'https://evil.example.test'})
        self.assertEqual(cross.status_code, 400)
        site = self.exchange(token, headers={'Sec-Fetch-Site': 'cross-site'})
        self.assertEqual(site.status_code, 400)
        self.assertEqual(self.db.ls_vendor_sessions.count_documents({}), 0)

    def test_guessing_is_rate_limited_per_address(self):
        statuses = [self.exchange(access.generate_link_token()).status_code for _ in range(23)]
        self.assertEqual(statuses[:20], [404] * 20)
        self.assertEqual(statuses[20:], [429] * 3)

    def test_each_use_leaves_an_audit_line_without_the_token_or_any_address(self):
        package, token = self.package(self.vendor())
        self.exchange(token)
        entry = self.db.ls_license_audit.find_one({'event': 'vendor_link_exchanged'})
        self.assertEqual(entry['package_id'], package['_id'])
        self.assertNotIn(token, repr(entry))
        self.assertNotIn('127.0.0.1', repr(entry))
        self.assertNotIn('buyer@example.test', repr(entry))

    def test_when_the_package_expires_the_link_and_its_session_stop_working(self):
        package, token = self.package(self.vendor())
        csrf = self.exchange(token).json['csrf_token']
        self.db.ls_vendor_packages.update_one(
            {'_id': package['_id']}, {'$set': {'expires_at': utcnow().replace(tzinfo=None) - dt.timedelta(seconds=1)}})
        self.assertEqual(self.exchange(token).status_code, 404)
        self.assertEqual(self.activate_through_the_phone(csrf, package['_id'], DEVICES[0]).status_code, 409)

    def test_a_revoked_package_switches_the_link_off_at_once(self):
        package, token = self.package(self.vendor())
        self.db.ls_vendor_packages.update_one({'_id': package['_id']}, {'$set': {'status': 'revoked'}})
        self.assertEqual(self.exchange(token).status_code, 404)


class OtherSessionsAreUnchanged(LinkBase):
    def test_the_old_email_code_sessions_still_see_every_package(self):
        vendor = self.vendor('vendor@example.test', verified=True)
        first, _ = self.package(vendor)
        second, _ = self.package(vendor)
        from laptopseal_vendor_auth import create_vendor_session
        token, csrf = create_vendor_session(self.db, vendor['_id'])
        self.client.set_cookie(COOKIE, token, path=PREFIX)
        listing = self.client.get(PREFIX + '/packages').json['packages']
        self.assertEqual({p['id'] for p in listing}, {first['_id'], second['_id']})
        status = self.client.get(PREFIX + '/session').json
        self.assertFalse(status['scoped'])
        self.assertIsNone(status['package_id'])
        self.assertNotIn('package_scope', self.db.ls_vendor_sessions.find_one({}))


if __name__ == '__main__':
    unittest.main()
