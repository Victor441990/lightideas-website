"""Activation KEY for a vendor package (the first / only laptop).

Every paid package gets one random key. The customer pastes it into LaptopSeal's
existing license box. Rules, kept deliberately simple:

  * One key per package, valid exactly as long as the package (30 days from purchase).
  * The first laptop to use it takes one normal slot and the key is then tied to THAT
    laptop. The same laptop can use it again (reinstall) without taking another slot.
  * A different laptop is refused ("use the link for more laptops").
  * Only a hash of the key is used to find the package. An encrypted copy is kept so the
    confirmation page and the "resend" email can show the SAME key again.

Nothing here talks to the desktop app: the existing key box already calls
/laptopseal/activate_key and /laptopseal/check_license, which now understand these keys.
"""

import datetime as dt
import os
import re
import secrets
import uuid

from cryptography.fernet import Fernet, InvalidToken
from pymongo import ReturnDocument

from laptopseal_vendor import (
    VendorLicenseError, _in_transaction, _stored, device_digest, utcnow,
)
from laptopseal_vendor_auth import _hash

KEY_PREFIX = 'LSK'
KEY_BODY_LENGTH = 20                         # 20 characters x 5 bits = 100 bits of randomness
# Crockford base32: no I, L, O or U, so a key read from an email is hard to mistype.
_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
_CANONICAL = re.compile(r'^LSK[' + _ALPHABET + r']{20}$')
_CONFUSABLE = str.maketrans({'O': '0', 'I': '1', 'L': '1'})


class KeyRefused(Exception):
    """A key could not be used. `reason` is one of the REASONS below."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


REASONS = ('invalid', 'expired', 'revoked', 'other_laptop', 'no_slots')


# --- format ------------------------------------------------------------------

def generate_key():
    body = ''.join(secrets.choice(_ALPHABET) for _ in range(KEY_BODY_LENGTH))
    return KEY_PREFIX + '-' + '-'.join(body[i:i + 4] for i in range(0, KEY_BODY_LENGTH, 4))


def canonical_key(value):
    """Return LSK + 20 characters, or None. Forgives case, spaces, dashes and look-alikes."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    text = re.sub(r'[\s\-_]', '', value).upper()
    if not text.startswith(KEY_PREFIX):
        return None
    text = KEY_PREFIX + text[len(KEY_PREFIX):].translate(_CONFUSABLE)
    return text if _CANONICAL.fullmatch(text) else None


def looks_like_key(value):
    return canonical_key(value) is not None


def key_hash(value):
    """Lookup hash. Needs the licensing pepper (raises RuntimeError without it)."""
    canonical = canonical_key(value)
    if canonical is None:
        raise ValueError('Not an activation key.')
    return _hash('vendor-activation-key:' + canonical)


# --- storage -----------------------------------------------------------------

def cipher_from_env():
    """Fernet built from LAPTOPSEAL_DELIVERY_KEY at call time, or None if unusable."""
    raw = os.environ.get('LAPTOPSEAL_DELIVERY_KEY', '')
    if not raw:
        return None
    try:
        return Fernet(raw.encode('ascii'))
    except (ValueError, UnicodeEncodeError):
        return None


def access_is_configured():
    """True when keys can be issued, shown again and found: pepper and delivery key both set."""
    try:
        key_hash(generate_key())
    except RuntimeError:
        return False
    return cipher_from_env() is not None


def new_key_fields(cipher):
    """Fields to store on a NEW package. The plain key is never stored."""
    if cipher is None:
        raise RuntimeError('Secure key delivery is not configured.')
    key = generate_key()
    return {'key_hash': key_hash(key),
            'key_encrypted': cipher.encrypt(key.encode('ascii')).decode('ascii'),
            'key_device_hash': None, 'key_bound_at': None}


def reveal_key(package, cipher):
    """The package's key in plain text, or None if it has none / cannot be decrypted."""
    token = (package or {}).get('key_encrypted')
    if not token or cipher is None:
        return None
    try:
        return cipher.decrypt(token.encode('ascii')).decode('ascii')
    except (InvalidToken, ValueError):
        return None


def ensure_key(db, package, cipher):
    """Give an OLDER package (issued before keys existed) its key, once. Returns the key.

    A package that already has a key keeps it unchanged: this never replaces a key.
    """
    existing = reveal_key(package, cipher)
    if existing or package.get('key_hash'):
        return existing
    fields = new_key_fields(cipher)
    updated = db.ls_vendor_packages.update_one(
        {'_id': package['_id'], 'key_hash': {'$exists': False}}, {'$set': fields})
    if updated.modified_count != 1:                      # someone else created one first
        return reveal_key(db.ls_vendor_packages.find_one({'_id': package['_id']}), cipher)
    package.update(fields)
    return reveal_key(package, cipher)


# --- using a key -------------------------------------------------------------

def _find_package(db, raw_key, opts):
    return db.ls_vendor_packages.find_one({'key_hash': key_hash(raw_key)}, **opts)


def _usable_package(db, package, now):
    if package.get('environment') == 'test' and (
            os.environ.get('LAPTOPSEAL_TEST_MODE') != '1' or db.name != 'laptopseal_test'):
        raise KeyRefused('invalid')
    if package.get('status') != 'active':
        raise KeyRefused('revoked')
    if package['expires_at'] <= now:
        raise KeyRefused('expired')


def redeem_key(db, raw_key, device_id, *, now=None, transaction_runner=None):
    """Use a key on a laptop. Returns {'package': ..., 'allocation': ..., 'new_slot': bool}.

    Raises KeyRefused(reason). All writes happen in one transaction on the real database;
    where there is none (the in-memory test database) any partial write is undone by hand.
    """
    if canonical_key(raw_key) is None:
        raise KeyRefused('invalid')
    try:
        device_hash = device_digest(device_id)
    except VendorLicenseError:
        raise KeyRefused('invalid')
    now = _stored(now or utcnow())

    def work(session):
        opts = {'session': session} if session is not None else {}
        package = _find_package(db, raw_key, opts)
        if not package:
            raise KeyRefused('invalid')
        _usable_package(db, package, now)
        bound = package.get('key_device_hash')
        if bound and bound != device_hash:
            raise KeyRefused('other_laptop')
        allocation = db.ls_vendor_allocations.find_one(
            {'package_id': package['_id'], 'device_hash': device_hash}, **opts)
        created = False
        if allocation is None:
            updated = db.ls_vendor_packages.find_one_and_update(
                {'_id': package['_id'], 'status': 'active', 'expires_at': {'$gt': now},
                 'allocated_count': {'$lt': package['max_devices']}},
                {'$inc': {'allocated_count': 1}}, return_document=ReturnDocument.AFTER, **opts)
            if not updated:
                raise KeyRefused('no_slots')
            allocation = {'_id': uuid.uuid4().hex, 'package_id': package['_id'],
                          'vendor_id': package['vendor_id'], 'device_hash': device_hash,
                          'slot': updated['allocated_count'], 'allocated_at': now, 'via': 'key'}
            db.ls_vendor_allocations.insert_one(allocation, **opts)
            created = True
        if not bound:
            tie = db.ls_vendor_packages.update_one(
                {'_id': package['_id'], 'key_device_hash': None},
                {'$set': {'key_device_hash': device_hash, 'key_bound_at': now}}, **opts)
            if tie.modified_count != 1:                    # another laptop tied the key first
                if created:                                # undo our slot (no transaction in tests)
                    db.ls_vendor_allocations.delete_one({'_id': allocation['_id']}, **opts)
                    db.ls_vendor_packages.update_one(
                        {'_id': package['_id']}, {'$inc': {'allocated_count': -1}}, **opts)
                raise KeyRefused('other_laptop')
        fresh = db.ls_vendor_packages.find_one({'_id': package['_id']}, **opts)
        return {'package': fresh, 'allocation': allocation, 'new_slot': created}

    return _in_transaction(db, work, transaction_runner)


def key_license_status(db, raw_key, device_id, *, now=None):
    """What /laptopseal/check_license answers for a key. Returns None if it is not a key.

    Valid only for the laptop the key is tied to and only while that laptop still holds
    its slot, so removing the slot (admin unbind) switches the laptop off at its next check.
    """
    if canonical_key(raw_key) is None:
        return None
    now_naive = _stored(now or utcnow())
    invalid = {'valid': False, 'tier': 'free'}
    try:
        device_hash = device_digest(device_id)
        package = _find_package(db, raw_key, {})
    except (VendorLicenseError, ValueError, TypeError):
        return invalid
    if not package or package.get('key_device_hash') != device_hash:
        return invalid
    try:
        _usable_package(db, package, now_naive)
    except KeyRefused as refused:
        return dict(invalid, error='License expired') if refused.reason == 'expired' else invalid
    if not db.ls_vendor_allocations.find_one({'package_id': package['_id'],
                                              'device_hash': device_hash}):
        return invalid
    expires = package['expires_at']
    return {'valid': True, 'tier': package['plan_id'], 'email': '',
            'days_left': max(0, (expires - now_naive).days),
            'expires_at': expires.strftime('%d %B %Y'),
            'expires_at_utc': expires.replace(tzinfo=dt.timezone.utc).isoformat(),
            'server_time_utc': now_naive.replace(tzinfo=dt.timezone.utc).isoformat(),
            'devices_used': package['allocated_count'], 'max_devices': package['max_devices']}
