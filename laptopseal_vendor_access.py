"""Activation KEY and activation LINK for a vendor package.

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

The LINK is for every laptop after the first. It carries a 256-bit random token in the part
of the web address after "#", which browsers never send to a server. The token is tied to ONE
package, lasts as long as that package, and is stored the same way as the key (a hash to find
it, an encrypted copy so the same link can be sent again).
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


# --- the link -----------------------------------------------------------------

LINK_TOKEN = re.compile(r'^[A-Za-z0-9_-]{43}$')        # secrets.token_urlsafe(32) is 43 characters
LINK_PATH = '/laptopseal/vendor/link'


def generate_link_token():
    return secrets.token_urlsafe(32)


def valid_link_token(value):
    return isinstance(value, str) and LINK_TOKEN.fullmatch(value) is not None


def link_hash(token):
    if not valid_link_token(token):
        raise ValueError('Not an activation link token.')
    return _hash('vendor-access-link:' + token)


def link_url(token, base):
    """The web address a customer opens. The token sits after the '#', so it is never sent to
    the server by the browser, written to server logs, or passed on in a Referer header."""
    return base.rstrip('/') + LINK_PATH + '#t=' + token


def new_link_fields(cipher):
    if cipher is None:
        raise RuntimeError('Secure link delivery is not configured.')
    token = generate_link_token()
    return {'link_hash': link_hash(token),
            'link_encrypted': cipher.encrypt(token.encode('ascii')).decode('ascii')}


def new_access_fields(cipher):
    """Key AND link fields for a NEW package."""
    return {**new_key_fields(cipher), **new_link_fields(cipher)}


def reveal_link_token(package, cipher):
    token = (package or {}).get('link_encrypted')
    if not token or cipher is None:
        return None
    try:
        return cipher.decrypt(token.encode('ascii')).decode('ascii')
    except (InvalidToken, ValueError):
        return None


def ensure_access(db, package, cipher):
    """Make sure an OLDER package has both a key and a link. Never replaces one that exists.

    Returns (key, link_token); either is None only if it exists but cannot be decrypted.
    """
    key = ensure_key(db, package, cipher)
    token = reveal_link_token(package, cipher)
    if not token and not package.get('link_hash'):
        fields = new_link_fields(cipher)
        updated = db.ls_vendor_packages.update_one(
            {'_id': package['_id'], 'link_hash': {'$exists': False}}, {'$set': fields})
        if updated.modified_count == 1:
            package.update(fields)
        else:                                          # someone else created one first
            package.update({k: v for k, v in db.ls_vendor_packages.find_one(
                {'_id': package['_id']}).items() if k in ('link_hash', 'link_encrypted')})
        token = reveal_link_token(package, cipher)
    return key, token


def package_for_link(db, token, *, now=None, **opts):
    """The package a link belongs to, or None. Expired, revoked and unknown links look the same."""
    if not valid_link_token(token):
        return None
    now = _stored(now or utcnow())
    package = db.ls_vendor_packages.find_one({'link_hash': link_hash(token)}, **opts)
    if not package:
        return None
    try:
        _usable_package(db, package, now)
    except KeyRefused:
        return None
    return package


# --- admin: unbind a laptop ------------------------------------------------------

class UnbindError(Exception):
    """The package or the laptop's slot was not found."""


def unbind_allocation(db, package_id, allocation_id, *, now=None, transaction_runner=None):
    """OWNER-ONLY. Give one laptop's slot back so that laptop (or a replacement) can activate again.

    Used by hand from the admin dashboard when, for example, a laptop's hardware fingerprint
    changed. It removes that laptop's slot, frees one slot in the package, and if the package
    key was tied to that laptop it unties the key too. The removed laptop stops working at its
    next online check. Slot numbers are kept tidy (no gaps) so the next activation cannot clash.
    Customers can never call this.
    """
    now = _stored(now or utcnow())

    def work(session):
        opts = {'session': session} if session is not None else {}
        package = db.ls_vendor_packages.find_one({'_id': package_id}, **opts)
        allocation = db.ls_vendor_allocations.find_one(
            {'_id': allocation_id, 'package_id': package_id}, **opts)
        if not package or not allocation:
            raise UnbindError('not_found')
        highest = package['allocated_count']
        db.ls_vendor_allocations.delete_one({'_id': allocation_id}, **opts)
        if allocation['slot'] < highest:
            last = db.ls_vendor_allocations.find_one(
                {'package_id': package_id, 'slot': highest}, **opts)
            if last:                       # move the highest slot into the gap
                db.ls_vendor_allocations.update_one(
                    {'_id': last['_id']}, {'$set': {'slot': allocation['slot']}}, **opts)
        db.ls_vendor_packages.update_one(
            {'_id': package_id, 'allocated_count': {'$gt': 0}}, {'$inc': {'allocated_count': -1}}, **opts)
        key_released = package.get('key_device_hash') == allocation['device_hash']
        if key_released:
            db.ls_vendor_packages.update_one(
                {'_id': package_id}, {'$set': {'key_device_hash': None, 'key_bound_at': None}}, **opts)
        db.ls_license_audit.insert_one({
            'event': 'vendor_device_unbound', 'package_id': package_id,
            'allocation_id': allocation_id, 'slot': allocation['slot'],
            'device_hint': allocation['device_hash'][:10], 'key_released': key_released,
            'created_at': now, 'actor': 'authenticated_admin'}, **opts)
        return {'slot': allocation['slot'], 'device_hint': allocation['device_hash'][:10],
                'key_released': key_released,
                'remaining_slots': package['max_devices'] - (highest - 1)}

    return _in_transaction(db, work, transaction_runner)


# --- admin: make a new key and/or link --------------------------------------------------

class RegenerateError(Exception):
    """`reason` is 'not_found' or 'inactive' (expired or revoked: there is nothing left to protect)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def regenerate_access(db, package_id, *, key=False, link=False, cipher, now=None, transaction_runner=None):
    """OWNER-ONLY. Replace a package's activation key and/or link, for example after one leaked.

    The old key or link stops working at once, because only the hash of the CURRENT one can find the
    package. Making a new LINK also ends every phone sign-in that was made with the old link. Making a
    new KEY starts it untied again: whoever uses the new key first on a laptop that already holds a slot
    (or takes a free one) ties it. Laptops that are already activated keep their slot; use the unbind
    tool for any laptop that should not be there. The package is marked "not emailed yet" because the
    buyer has not been sent the new ones. The key, the link and their hashes are never returned.
    """
    if not (key or link):
        raise ValueError('Choose the key, the link or both.')
    if cipher is None:
        raise RuntimeError('Secure key delivery is not configured.')
    now = _stored(now or utcnow())
    fields = {}
    if key:
        fields.update(new_key_fields(cipher))
    if link:
        fields.update(new_link_fields(cipher))

    def work(session):
        opts = {'session': session} if session is not None else {}
        package = db.ls_vendor_packages.find_one({'_id': package_id}, **opts)
        if not package:
            raise RegenerateError('not_found')
        if package.get('status') != 'active' or package['expires_at'] <= now:
            raise RegenerateError('inactive')
        updated = db.ls_vendor_packages.update_one(
            {'_id': package_id, 'status': 'active'},
            {'$set': fields, '$unset': {'access_emailed_at': '', 'access_email_count': ''}}, **opts)
        if updated.modified_count != 1:
            raise RegenerateError('inactive')
        revoked = 0
        if link:
            revoked = db.ls_vendor_sessions.update_many(
                {'package_scope': package_id, 'revoked_at': {'$exists': False}},
                {'$set': {'revoked_at': now}}, **opts).modified_count
        db.ls_license_audit.insert_one({
            'event': 'vendor_access_regenerated', 'package_id': package_id, 'key': bool(key), 'link': bool(link),
            'sessions_revoked': revoked,
            'old_key_hint': (package.get('key_hash') or '')[:10] if key else None,   # a hash prefix, not a secret
            'old_link_hint': (package.get('link_hash') or '')[:10] if link else None,
            'created_at': now, 'actor': 'authenticated_admin'}, **opts)
        return {'key': bool(key), 'link': bool(link), 'sessions_revoked': revoked}

    return _in_transaction(db, work, transaction_runner)


def admin_package_view(db, package):
    """What the owner sees about a package. Never the key, the link or any secret."""
    identity = db.ls_vendor_identities.find_one({'_id': package['vendor_id']}) or {}
    allocations = db.ls_vendor_allocations.find({'package_id': package['_id']}).sort('slot', 1)
    bound = package.get('key_device_hash')
    return {
        'id': package['_id'], 'email': identity.get('email', ''), 'plan_id': package['plan_id'],
        'status': package.get('status'), 'environment': package.get('environment'),
        'source': package.get('source'), 'purchase_reference': package.get('purchase_reference', ''),
        'issued_at': package['issued_at'].isoformat() + 'Z',
        'expires_at': package['expires_at'].isoformat() + 'Z',
        'max_devices': package['max_devices'], 'allocated_count': package['allocated_count'],
        'has_key': bool(package.get('key_hash')), 'key_tied_to': bound[:10] if bound else None,
        'has_link': bool(package.get('link_hash')),
        'allocations': [{'id': a['_id'], 'slot': a['slot'], 'device_hint': a['device_hash'][:10],
                         'allocated_at': a['allocated_at'].isoformat() + 'Z',
                         'via': a.get('via', 'qr')} for a in allocations]}


# --- admin: overview of every vendor package ---------------------------------------

def access_email_state(package):
    """(code, plain-English label) for whether the key and link were actually emailed."""
    has_both = bool(package.get('key_hash')) and bool(package.get('link_hash'))
    delivery = package.get('delivery_status')
    if package.get('source') == 'owner_issued':
        return ('owner', 'Owner package: not emailed' if not package.get('access_emailed_at')
                else 'Sent ' + str(package.get('access_email_count', 1)) + 'x')
    if not has_both:
        if delivery == 'sent':
            return ('old_email_only', 'Old email only, no key/link yet (use Resend)')
        return ('no_access', 'No key/link yet')
    if package.get('access_emailed_at'):
        return ('sent', 'Sent ' + str(package.get('access_email_count', 1)) + 'x')
    if delivery == 'skipped_test':
        return ('test_mode', 'Test mode: no email sent')
    if delivery in ('pending', 'sending'):
        return ('pending', 'Email not sent yet (will retry)')
    return ('not_emailed', 'Created, not emailed yet')


def admin_overview(db, *, now=None, limit=500):
    """OWNER-ONLY: every vendor package, newest first, plus totals. Never any secret."""
    now = _stored(now or utcnow())
    packages = list(db.ls_vendor_packages.find({}).sort('issued_at', -1).limit(limit))
    emails = {i['_id']: i.get('email', '') for i in db.ls_vendor_identities.find(
        {'_id': {'$in': list({p['vendor_id'] for p in packages})}})}
    opened = {}
    for entry in db.ls_license_audit.find({'event': 'vendor_link_exchanged'}):
        opened[entry.get('package_id')] = opened.get(entry.get('package_id'), 0) + 1
    rows = []
    summary = {'total': 0, 'live': 0, 'test': 0, 'active': 0, 'expired': 0, 'revoked': 0,
               'slots_used': 0, 'slots_total': 0, 'keys_unused': 0, 'keys_tied': 0,
               'no_key_yet': 0, 'links_opened': 0, 'live_revenue_naira': 0}
    for p in packages:
        if p.get('status') != 'active':
            state = 'revoked'
        elif p['expires_at'] <= now:
            state = 'expired'
        else:
            state = 'active'
        environment = p.get('environment')
        paid = p.get('source') == 'paystack_verified' and environment == 'production'
        key = 'none' if not p.get('key_hash') else ('tied' if p.get('key_device_hash') else 'unused')
        email_code, email_label = access_email_state(p)
        summary['total'] += 1
        summary['live' if environment == 'production' else 'test'] += 1
        summary[state] += 1
        if state == 'active':
            summary['slots_used'] += p['allocated_count']
            summary['slots_total'] += p['max_devices']
        if environment == 'production':
            summary['keys_unused'] += key == 'unused'
            summary['keys_tied'] += key == 'tied'
            summary['no_key_yet'] += key == 'none'
        summary['links_opened'] += opened.get(p['_id'], 0)
        if paid:
            summary['live_revenue_naira'] += p.get('amount_kobo', 0) // 100
        rows.append({
            'id': p['_id'], 'email': emails.get(p['vendor_id'], ''), 'plan_id': p['plan_id'],
            'price_naira': p.get('amount_kobo', 0) // 100, 'source': p.get('source'),
            'environment': environment, 'state': state, 'issued_at': p['issued_at'].isoformat() + 'Z',
            'expires_at': p['expires_at'].isoformat() + 'Z',
            'days_left': max(0, (p['expires_at'] - now).days) if state == 'active' else 0,
            'max_devices': p['max_devices'], 'allocated_count': p['allocated_count'],
            'key': key, 'link': 'created' if p.get('link_hash') else 'none',
            'link_opened': opened.get(p['_id'], 0),
            'email_code': email_code, 'email_label': email_label,
            'access_emailed_at': (p['access_emailed_at'].isoformat() + 'Z')
            if p.get('access_emailed_at') else None})
    return {'summary': summary, 'packages': rows}
