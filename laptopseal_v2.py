"""LaptopSeal 2.0 licensing core (flat plan, N2,000 per 30 days, up to 50 laptops per account).

Design: LICENSING_V2_PLAN.md and LICENSING_V2_PHASE0_DESIGN.md. Everything here is new and uses its own
`lv2_` collections. Nothing in the old licensing system is read or changed. Functions take the database
and the current time as arguments so they can be tested without Paystack, email or a clock.
"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets

from cryptography.fernet import Fernet, InvalidToken
from pymongo.errors import DuplicateKeyError

PRICE_KOBO = 200000
PERIOD = dt.timedelta(days=30)
CARD_RETRY_MARGIN = dt.timedelta(hours=24)
MAX_LAPTOPS = 50                            # new-laptop places that come with EACH payment
# A laptop works until the end of the payment it is tied to. With this True (Victor's choice), a background refresh moves a laptop,
# at no cost, to the open payment that lasts longest, so card auto-renewals carry on without anyone signing in again. (The laptop is
# then tied to that newer payment, so a reversal of that payment is what locks it.) With False, a laptop whose payment has ended
# stays locked until someone signs in again in the app, which also costs no place.
ROLL_LAPTOPS_OVER_AUTOMATICALLY = True
FLAG_NEW_LAPTOPS_7D = 10
FLAG_TOTAL_LAPTOPS = 40
PURPOSE = 'lv2-licence'
# The 5-digit code is protected by lockouts and rate limits, not by slow hashing (100,000 possible codes can be tried offline
# at any hashing speed). A slow hash only lets attackers tie up the website's workers, so it is kept cheap: about 50 ms
# on a laptop instead of 450 ms. Stored hashes remember their own iteration count, so this can change at any time.
PIN_ITERATIONS_DEFAULT = 30_000
PIN_ITERATIONS = PIN_ITERATIONS_DEFAULT      # tests may lower this; the default is what ships
SIGNUP_HOLD = dt.timedelta(minutes=30)      # a half-finished sign-up cannot be taken over by another device for this long
RESET_COOLDOWN = dt.timedelta(seconds=60)
# A laptop that is not the main laptop can ask to become it. It takes effect after this wait, so the owner (or the current main
# laptop) has time to notice the email and cancel. Set to dt.timedelta(0) to make takeover instant.
MAIN_TAKEOVER_DELAY = dt.timedelta(hours=24)
MAIN_TAKEOVER_COOLDOWN = dt.timedelta(hours=1)      # after the main laptop cancels a request, nobody can ask again for this long
RESET_EMAILS_PER_HOUR = 5
COMPONENT_NAMES = ('system_uuid', 'board_serial', 'disk_serial', 'cpu_id')
MIN_COMPONENT_MATCHES = 2
USAGE_BATCH_LIMIT = 200

_EMAIL = re.compile(r'^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$')
_WEAK_PINS = {'00000', '11111', '22222', '33333', '44444', '55555', '66666', '77777', '88888', '99999',
              '12345', '54321', '01234', '43210', '67890', '09876', '12321', '10101', '13579', '24680',
              '11223', '12121', '00001', '00123', '98765', '12312', '11122', '20202', '99998', '10000'}
_JUNK_FRAGMENTS = ('o.e.m', 'default string', 'to be filled', 'not specified', 'not applicable', 'unknown',
                   'system serial', 'base board', 'serial number', 'none', 'n/a', 'null', 'invalid')


class V2Error(Exception):
    def __init__(self, message, status=400, code=None, extra=None):
        super().__init__(message)
        self.message, self.status, self.code, self.extra = message, status, code, extra or {}


def utcnow():
    return dt.datetime.utcnow()


def iso(value):
    return value.replace(microsecond=0).isoformat() + 'Z' if value else None


# ------------------------------------------------------------------ setup
def ensure_indexes(db):
    db.lv2_accounts.create_index('email', unique=True, sparse=True, name='lv2_email')
    db.lv2_accounts.create_index('phone', unique=True, sparse=True, name='lv2_phone')
    db.lv2_payments.create_index('reference', unique=True, name='lv2_payment_reference')
    db.lv2_intents.create_index('reference', unique=True, name='lv2_intent_reference')
    db.lv2_intents.create_index('created_at', expireAfterSeconds=7 * 86400, name='lv2_intent_expiry')
    db.lv2_laptops.create_index([('account_id', 1), ('removed_at', 1)], name='lv2_laptops_by_account')
    db.lv2_usage.create_index([('laptop_id', 1), ('event_id', 1)], unique=True, name='lv2_usage_unique')
    db.lv2_attempts.create_index('expires_at', expireAfterSeconds=0, name='lv2_attempts_expiry')
    db.lv2_resets.create_index('expires_at', expireAfterSeconds=0, name='lv2_resets_expiry')
    db.lv2_rate.create_index('expires_at', expireAfterSeconds=0, name='lv2_rate_expiry')


def _secret(name, fallback=None):
    value = os.environ.get(name) or (os.environ.get(fallback) if fallback else '')
    if not value:
        raise V2Error('Licensing is not configured.', 503)
    return value


def _pepper():
    return _secret('LAPTOPSEAL_V2_PEPPER', 'LAPTOPSEAL_LICENSE_PEPPER')


def _digest(*parts):
    return hashlib.sha256(('|'.join(str(p) for p in (_pepper(),) + parts)).encode('utf-8')).hexdigest()


# ------------------------------------------------------------------ people details
def normalise_email(value):
    text = str(value or '').strip().lower()
    return text if len(text) <= 254 and _EMAIL.fullmatch(text) else None


def normalise_phone(value):
    """Nigerian numbers: 08012345678, 2348012345678 and +2348012345678 all become 2348012345678."""
    digits = re.sub(r'[\s\-().+]', '', str(value or ''))
    if not digits.isdigit():
        return None
    if digits.startswith('234') and len(digits) == 13:
        return digits
    if digits.startswith('0') and len(digits) == 11:
        return '234' + digits[1:]
    if len(digits) == 10 and digits[0] in '789':
        return '234' + digits
    return None


def clean_name(value):
    name = ' '.join(str(value or '').split())
    return name if 2 <= len(name) <= 80 else None


def pin_problem(pin):
    """None when the code is acceptable, otherwise the sentence to show the customer."""
    text = str(pin or '')
    if not re.fullmatch(r'\d{5}', text):
        return 'The code must be exactly 5 digits.'
    if text in _WEAK_PINS or len(set(text)) == 1:
        return 'That code is too easy to guess. Please choose another.'
    return None


def hash_pin(pin, salt=None):
    salt = salt or secrets.token_bytes(16)
    raw = hashlib.pbkdf2_hmac('sha256', (_pepper() + str(pin)).encode('utf-8'), salt, PIN_ITERATIONS)
    return 'pbkdf2$%d$%s$%s' % (PIN_ITERATIONS, salt.hex(), raw.hex())


def check_pin(stored, pin):
    try:
        _scheme, iterations, salt, expected = stored.split('$')
        raw = hashlib.pbkdf2_hmac('sha256', (_pepper() + str(pin)).encode('utf-8'),
                                  bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(raw.hex(), expected)
    except (ValueError, AttributeError):
        return False


_DUMMY_HASH = None


def _dummy_check(pin):
    """Unknown accounts do the same amount of work as real ones, so timing gives nothing away."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_pin('00000', b'\x00' * 16)
    check_pin(_DUMMY_HASH, pin)


# ------------------------------------------------------------------ lockouts and rate limits
def _attempt_key(identifier):
    """The same person typing 0803..., +234803... or 234803... shares ONE budget of wrong tries."""
    text = str(identifier or '').strip().lower()
    return _digest('attempts', normalise_email(text) or normalise_phone(text) or text)


def lock_state(db, identifier, now):
    """('open'|'locked'|'hard', seconds_left). Works identically for unknown and known identifiers."""
    doc = db.lv2_attempts.find_one({'_id': _attempt_key(identifier)})
    if not doc:
        return 'open', 0
    if doc.get('hard'):
        return 'hard', 0
    until = doc.get('locked_until')
    if until and until > now:
        return 'locked', int((until - now).total_seconds())
    return 'open', 0


def record_failure(db, identifier, now):
    key = _attempt_key(identifier)
    doc = db.lv2_attempts.find_one_and_update(
        {'_id': key}, {'$inc': {'streak': 1, 'total': 1}, '$set': {'expires_at': now + dt.timedelta(days=30)}},
        upsert=True, return_document=True)
    updates = {}
    if doc['total'] >= 20:
        updates['hard'] = True
    if doc['streak'] >= 5:
        level = doc.get('level', 0)
        updates['locked_until'] = now + dt.timedelta(minutes=15 * (2 ** min(level, 6)))
        updates['level'] = level + 1
        updates['streak'] = 0
    if updates:
        db.lv2_attempts.update_one({'_id': key}, {'$set': updates})
    return doc['total'], bool(updates)


def record_success(db, identifier):
    key = _attempt_key(identifier)
    db.lv2_attempts.update_one({'_id': key, 'hard': {'$ne': True}}, {'$set': {'streak': 0, 'total': 0, 'level': 0},
                                                                    '$unset': {'locked_until': ''}})


def clear_attempts(db, *identifiers):
    for identifier in identifiers:
        db.lv2_attempts.delete_one({'_id': _attempt_key(identifier)})


def rate_ok(db, scope, sender, limit, window, now):
    """Simple per-sender limiter. The sender is kept only as a one-way hash, and only until the window ends."""
    key = _digest('rate', scope, sender)
    doc = db.lv2_rate.find_one_and_update({'_id': key, 'expires_at': {'$gt': now}}, {'$inc': {'count': 1}},
                                         return_document=True)
    if doc is None:
        db.lv2_rate.replace_one({'_id': key}, {'_id': key, 'count': 1, 'expires_at': now + window}, upsert=True)
        return True
    return doc['count'] <= limit


def _sign_in_refusal(db, identifier, now):
    state, seconds = lock_state(db, identifier, now)
    if state == 'hard':
        raise V2Error('Too many wrong tries. Use "Forgot my code" to unlock this account.', 429, 'hard_lock')
    if state == 'locked':
        raise V2Error('Too many wrong tries. Try again in %d minutes.' % max(1, (seconds + 59) // 60),
                      429, 'locked', {'retry_seconds': seconds})


# ------------------------------------------------------------------ accounts
def find_account(db, identifier):
    text = str(identifier or '').strip()
    email = normalise_email(text)
    if email:
        return db.lv2_accounts.find_one({'email': email})
    phone = normalise_phone(text)
    return db.lv2_accounts.find_one({'phone': phone}) if phone else None


def create_pending_account(db, name, email, phone, pin, now, device=None):
    """Starts sign-up. An account is not usable until its first payment is confirmed.

    `device` identifies the app instance making the request. A sign-up that is still open (someone may be paying right now)
    can only be replaced by the SAME device, or by anyone once it is 30 minutes old. Without this, a second sign-up using the
    same email would delete the first one, and the first person could pay and then find no account to unlock."""
    name, email, phone = clean_name(name), normalise_email(email), normalise_phone(phone)
    if not name:
        raise V2Error('Please enter your name.')
    if not email:
        raise V2Error('Please enter a valid email address.')
    if not phone:
        raise V2Error('Please enter a valid Nigerian phone number.')
    problem = pin_problem(pin)
    if problem:
        raise V2Error(problem)
    for field, value in (('email', email), ('phone', phone)):
        other = db.lv2_accounts.find_one({field: value})
        if other and other.get('status') == 'active':
            raise V2Error('An account with this %s already exists. Please sign in instead.' % field, 409, 'exists')
    device_hash = _digest('signup-device', device) if device else None
    for field, value in (('email', email), ('phone', phone)):
        for open_signup in db.lv2_accounts.find({field: value, 'status': 'pending'}):
            same_device = device_hash is None or open_signup.get('device') == device_hash
            if not same_device and now - open_signup['created_at'] < SIGNUP_HOLD:
                raise V2Error('A sign-up with these details is already in progress. Please finish paying, or try again in about 30 minutes.',
                              409, 'signup_in_progress')
    fields = {'name': name, 'email': email, 'phone': phone, 'pin_hash': hash_pin(pin), 'status': 'pending',
              'auto_renew': False, 'laptop_count': 0, 'created_at': now, 'device': device_hash}
    for field, value in (('email', email), ('phone', phone)):
        db.lv2_accounts.delete_many({field: value, 'status': 'pending'})
    account_id = 'acct_' + secrets.token_hex(10)
    try:
        db.lv2_accounts.insert_one(dict(fields, _id=account_id))
    except DuplicateKeyError:
        raise V2Error('An account with these details already exists. Please sign in instead.', 409, 'exists')
    return db.lv2_accounts.find_one({'_id': account_id})


# ------------------------------------------------------------------ payments
def new_intent(db, account, channel, now):
    if channel not in ('card', 'transfer'):
        raise V2Error('Choose card or bank transfer.')
    reference = 'lv2-' + secrets.token_hex(12)
    poll_secret = secrets.token_urlsafe(24)
    db.lv2_intents.insert_one({'reference': reference, 'account_id': account['_id'], 'channel': channel,
                               'poll_hash': _digest('poll', poll_secret), 'state': 'pending', 'created_at': now})
    return reference, poll_secret


def intent_for_poll(db, reference, poll_secret):
    intent = db.lv2_intents.find_one({'reference': str(reference or '')})
    if not intent or not hmac.compare_digest(intent['poll_hash'], _digest('poll', str(poll_secret or ''))):
        raise V2Error('Payment not found.', 404)
    return intent


def _parse_paid_at(value, fallback):
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo:
            parsed = parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return min(parsed, fallback + dt.timedelta(minutes=5))
    except (ValueError, TypeError):
        return fallback


def transaction_matches(tx, reference, account):
    """True only for a real, successful, exactly-priced payment for this account."""
    metadata = tx.get('metadata') or {}
    return (tx.get('status') == 'success' and tx.get('reference') == reference
            and tx.get('amount') == PRICE_KOBO and str(tx.get('currency') or 'NGN').upper() == 'NGN'
            and metadata.get('product') == 'laptopseal_v2' and metadata.get('account_id') == account['_id']
            and normalise_email((tx.get('customer') or {}).get('email')) == account['email'])


def _card_cipher():
    key = os.environ.get('LAPTOPSEAL_V2_CARD_KEY', '')
    return Fernet(key.encode()) if key else None


def access_until(db, account_id):
    latest = None
    for payment in db.lv2_payments.find({'account_id': account_id, 'status': 'paid'}):
        if latest is None or payment['period_end'] > latest:
            latest = payment['period_end']
    return latest


def record_payment(db, account, tx, source, now):
    """Records one confirmed payment, once. Repeats (webhook + polling, retries) are harmless."""
    reference = tx['reference']
    paid_at = _parse_paid_at(tx.get('paid_at'), now)
    try:
        db.lv2_payments.insert_one({
            'reference': reference, 'account_id': account['_id'], 'amount': tx['amount'], 'currency': 'NGN',
            'channel': tx.get('channel'), 'paid_at': paid_at, 'period_start': paid_at,
            'period_end': paid_at + PERIOD, 'status': 'paid', 'source': source, 'recorded_at': now,
            'places': MAX_LAPTOPS, 'places_used': 0})
        new = True
    except DuplicateKeyError:
        new = False
    update = {'status': 'active', 'access_until': access_until(db, account['_id']), 'last_payment_at': paid_at}
    auth = tx.get('authorization') or {}
    cipher = _card_cipher()
    if new and tx.get('channel') == 'card' and auth.get('reusable') and auth.get('authorization_code') and cipher:
        # Automatic renewal is switched on by the first card, never silently switched back on later:
        # a customer who turned it off and then pays by card once keeps their choice.
        if source == 'signup' or not account.get('card'):
            update['auto_renew'] = True
        update['card'] = {'token': cipher.encrypt(auth['authorization_code'].encode()).decode(),
                          'last4': str(auth.get('last4') or '')[-4:], 'brand': str(auth.get('brand') or auth.get('card_type') or '').strip(),
                          'reusable': True}
    db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': update, '$unset': {'renewal_failed_at': ''}})
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'payment', 'reference': reference,
                             'new': new, 'source': source})
    return new


def card_token(account):
    """The saved card's token, decrypted for ONE charge. None when there is no usable saved card."""
    card = account.get('card') or {}
    cipher = _card_cipher()
    if not card.get('reusable') or not card.get('token') or cipher is None:
        return None
    try:
        return cipher.decrypt(card['token'].encode()).decode()
    except (InvalidToken, ValueError):
        return None


def reverse_payment(db, reference, now, reason='refund'):
    """A refunded or charged-back payment stops counting. Access is worked out again from the payments that remain,
    so refunding one payment never touches the others. Returns the account, or None if the payment is unknown."""
    payment = db.lv2_payments.find_one_and_update(
        {'reference': str(reference or ''), 'status': 'paid'}, {'$set': {'status': 'reversed', 'reversed_at': now, 'reversal_reason': reason}})
    if payment is None:
        return None
    db.lv2_accounts.update_one({'_id': payment['account_id']}, {'$set': {'access_until': access_until(db, payment['account_id'])}})
    # Everything tied to this payment stops: its unused places close (it no longer counts as an open block) and every laptop that
    # used one of its places is locked. A locked laptop notices the next time it connects, or when its current licence runs out.
    locked = db.lv2_laptops.update_many(
        {'account_id': payment['account_id'], 'block': payment['reference']},
        {'$set': {'locked_at': now, 'locked_reason': 'payment_reversed', 'locked_block': payment['reference']}})
    db.lv2_audit.insert_one({'at': now, 'account_id': payment['account_id'], 'event': 'payment_reversed', 'reference': reference,
                             'reason': reason, 'laptops_locked': locked.modified_count})
    return db.lv2_accounts.find_one({'_id': payment['account_id']})


def unreverse_payment(db, reference, now):
    """The payment counts again (for example a dispute was decided in the business's favour): its unused places reopen and the
    laptops locked because of it are unlocked. Returns the account, or None if there is no reversed payment with that reference."""
    payment = db.lv2_payments.find_one_and_update(
        {'reference': str(reference or ''), 'status': 'reversed'},
        {'$set': {'status': 'paid'}, '$unset': {'reversed_at': '', 'reversal_reason': ''}})
    if payment is None:
        return None
    db.lv2_accounts.update_one({'_id': payment['account_id']}, {'$set': {'access_until': access_until(db, payment['account_id'])}})
    unlocked = db.lv2_laptops.update_many(
        {'account_id': payment['account_id'], 'locked_block': payment['reference'], 'locked_reason': 'payment_reversed'},
        {'$unset': {'locked_at': '', 'locked_reason': '', 'locked_block': ''}})
    db.lv2_audit.insert_one({'at': now, 'account_id': payment['account_id'], 'event': 'payment_restored', 'reference': reference,
                             'laptops_unlocked': unlocked.modified_count})
    return db.lv2_accounts.find_one({'_id': payment['account_id']})


def fulfil_intent(db, intent, tx, now):
    account = db.lv2_accounts.find_one({'_id': intent['account_id']})
    if not account and tx.get('status') == 'success':
        # Money was taken but the account it was for no longer exists. Never lose that silently: record it so it shows on
        # the admin dashboard, and tell the customer to contact us.
        db.lv2_intents.update_one({'_id': intent['_id']}, {'$set': {'state': 'orphan_paid'}})
        db.lv2_audit.insert_one({'at': now, 'account_id': intent['account_id'], 'event': 'orphan_payment', 'reference': intent['reference']})
        raise V2Error('We received your payment but could not find the account it was for. Please contact us on WhatsApp with this payment '
                      'reference: %s' % intent['reference'], 409, 'orphan')
    if not account or not transaction_matches(tx, intent['reference'], account):
        raise V2Error('Payment could not be confirmed.', 400)
    record_payment(db, account, tx, 'signup' if account.get('status') == 'pending' else 'renewal', now)
    db.lv2_intents.update_one({'_id': intent['_id']}, {'$set': {'state': 'paid', 'paid_at': now}})
    return db.lv2_accounts.find_one({'_id': account['_id']})


def licence_end(account):
    """When a laptop's licence file stops working. Card accounts get a 24 hour retry margin."""
    end = account.get('access_until')
    if end is None:
        return None
    card = account.get('card') or {}
    if account.get('auto_renew') and card.get('reusable'):
        return end + CARD_RETRY_MARGIN
    return end


# ------------------------------------------------------------------ laptops
def _usable(value):
    text = str(value or '').strip().lower()
    if len(text) < 4 or len(set(text)) == 1 or set(text) <= set('0f-_ .'):
        return None
    if any(fragment in text for fragment in _JUNK_FRAGMENTS) or text in ('123456789', '1234567890', '0123456789'):
        return None
    return text


def normalise_components(raw):
    raw = raw if isinstance(raw, dict) else {}
    parts = {}
    for name in COMPONENT_NAMES:
        value = _usable(raw.get(name))
        if value:
            parts[name] = _digest('hw', name, value)
    install = str(raw.get('install_id') or '').strip().lower()
    install_hash = _digest('install', install) if len(install) >= 16 else None
    if len(parts) < MIN_COMPONENT_MATCHES and not install_hash:
        raise V2Error('This laptop could not be identified. Please try again, or contact support.', 400)
    return parts, install_hash


def _same_laptop(doc, parts, install_hash):
    if len(parts) >= MIN_COMPONENT_MATCHES:
        return sum(1 for name, value in parts.items() if doc.get('components', {}).get(name) == value) >= MIN_COMPONENT_MATCHES
    return bool(install_hash) and doc.get('install') == install_hash


def find_laptop(db, account_id, parts, install_hash):
    for doc in db.lv2_laptops.find({'account_id': account_id}):
        if _same_laptop(doc, parts, install_hash):
            return doc
    return None


# Every payment is its own "block": 50 places for NEW laptops, and 30 days. Blocks run side by side. A laptop is tied to the
# block whose place it used, and works only until that block's 30 days end (unless it is moved to a newer block, see below).
def open_blocks(db, account_id, now):
    """Paid, not reversed, not yet ended. Soonest-ending first."""
    blocks = [p for p in db.lv2_payments.find({'account_id': account_id, 'status': 'paid'}) if p['period_end'] > now]
    return sorted(blocks, key=lambda p: p['period_end'])


def block_places_left(block):
    return max(0, block.get('places', MAX_LAPTOPS) - block.get('places_used', 0))


def places_summary(db, account_id, now):
    blocks = open_blocks(db, account_id, now)
    rows = [{'reference': b['reference'], 'ends': b['period_end'], 'places': b.get('places', MAX_LAPTOPS),
             'used': b.get('places_used', 0), 'left': block_places_left(b)} for b in blocks]
    return {'blocks': rows, 'places_total': sum(r['places'] for r in rows), 'places_used': sum(r['used'] for r in rows),
            'places_left': sum(r['left'] for r in rows)}


def _draw_place(db, account_id, now):
    """Takes one new-laptop place from the open block that ends soonest. One atomic step per block, so two laptops
    activating at the same moment can never both take the last place. Returns the block's reference, or None."""
    for block in open_blocks(db, account_id, now):
        taken = db.lv2_payments.find_one_and_update(
            {'_id': block['_id'], 'status': 'paid', 'period_end': {'$gt': now},
             '$or': [{'places_used': {'$exists': False}}, {'places_used': {'$lt': block.get('places', MAX_LAPTOPS)}}]},
            {'$inc': {'places_used': 1}})
        if taken is not None:
            return block['reference']
    return None


def _margin_end(account, block):
    card = account.get('card') or {}
    if account.get('auto_renew') and card.get('reusable'):
        return block['period_end'] + CARD_RETRY_MARGIN
    return block['period_end']


def laptop_licence_end(db, account, laptop):
    """When THIS laptop stops working: the end of the payment it is tied to (plus the card retry margin). None if that payment
    no longer counts (reversed). Laptops with no payment tie at all (old records) follow the account's overall end."""
    if 'block' not in laptop:
        return licence_end(account)
    block = db.lv2_payments.find_one({'reference': laptop['block']}) if laptop.get('block') else None
    if block is None or block.get('status') != 'paid':
        return None
    return _margin_end(account, block)


def laptop_plan_end(db, account, laptop):
    """The date the customer paid up to for THIS laptop (what screens show). The licence itself can run a day longer on card accounts."""
    if 'block' not in laptop:
        return account.get('access_until')
    block = db.lv2_payments.find_one({'reference': laptop['block']}) if laptop.get('block') else None
    return block['period_end'] if block and block.get('status') == 'paid' else None


def move_to_later_payment(db, account_id, laptop, now, always_when_ended_only=False):
    """Moves a laptop to the open payment that lasts longest, if its own payment has ended (or was cleared) or, unless
    `always_when_ended_only`, if a later-ending payment exists. No place is used. Returns the (possibly updated) laptop."""
    if 'block' not in laptop:
        return laptop
    blocks = open_blocks(db, account_id, now)
    if not blocks:
        return laptop
    current = db.lv2_payments.find_one({'reference': laptop['block']}) if laptop.get('block') else None
    current_end = current['period_end'] if current and current.get('status') == 'paid' else None
    ended = current_end is None or current_end <= now
    if not ended and (always_when_ended_only or blocks[-1]['period_end'] <= current_end):
        return laptop
    return retie_laptop(db, account_id, laptop, now)


def retie_laptop(db, account_id, laptop, now):
    """Moves a laptop the account has used before to the open block that lasts longest. It costs no place: the laptop was
    already counted when it first drew one."""
    blocks = open_blocks(db, account_id, now)
    if not blocks:
        return laptop
    db.lv2_laptops.update_one({'_id': laptop['_id']}, {'$set': {'block': blocks[-1]['reference']}})
    db.lv2_audit.insert_one({'at': now, 'account_id': account_id, 'event': 'laptop_moved_to_payment', 'laptop_id': laptop['_id'],
                             'reference': blocks[-1]['reference']})
    return db.lv2_laptops.find_one({'_id': laptop['_id']})


def _locked_error():
    return V2Error('This laptop is locked because a payment it was activated with was reversed. Please contact support.',
                   403, 'laptop_locked')


def activate_laptop(db, account, raw_components, now, label=None, app_version=None, notify=None):
    """Registers a laptop on the account (an explicit sign-in or a payment, never a background refresh).

    A laptop this account has used before is always recognised and costs no place, even if it was removed and restored. Only a
    genuinely new laptop takes one of the 50 places of an open payment block (the block that ends soonest first)."""
    parts, install_hash = normalise_components(raw_components)
    existing = find_laptop(db, account['_id'], parts, install_hash)
    if existing and existing.get('removed_at'):
        # Removal means "stop this laptop working". Without this, anyone who knows the code could just sign the
        # removed laptop back in. Only the owner can bring it back (restore_laptop), and that costs no new place.
        raise V2Error('This laptop was removed from the account. The account owner can restore it from My Account on another laptop.',
                      403, 'laptop_removed')
    if existing and existing.get('locked_at'):
        raise _locked_error()
    if existing:
        db.lv2_laptops.update_one({'_id': existing['_id']}, {'$set': {
            'last_seen': now, 'app_version': app_version or existing.get('app_version'),
            'components': dict(existing.get('components', {}), **parts), 'install': install_hash or existing.get('install')}})
        if label:
            db.lv2_laptops.update_one({'_id': existing['_id']}, {'$set': {'label': clean_label(label)}})
        existing = db.lv2_laptops.find_one({'_id': existing['_id']})
        # An explicit sign-in or payment always moves a laptop whose payment has ended to one that is still running (no place used).
        existing = move_to_later_payment(db, account['_id'], existing, now, always_when_ended_only=not ROLL_LAPTOPS_OVER_AUTOMATICALLY)
        return existing, False
    block_reference = _draw_place(db, account['_id'], now)
    if block_reference is None:
        raise V2Error('This account has used all its new-laptop places for now. Each payment opens 50 new places for 30 days, so '
                      'pay again to open more. Laptops this account has used before are always recognised and cost no place.',
                      409, 'laptop_limit')
    try:
        laptop_id = 'lap_' + secrets.token_hex(10)
        db.lv2_laptops.insert_one({'_id': laptop_id, 'account_id': account['_id'], 'components': parts,
                                   'install': install_hash, 'weak': len(parts) < MIN_COMPONENT_MATCHES,
                                   'label': clean_label(label), 'first_seen': now, 'last_seen': now,
                                   'removed_at': None, 'app_version': app_version, 'block': block_reference})
        created = True
    except Exception:
        db.lv2_payments.update_one({'reference': block_reference}, {'$inc': {'places_used': -1}})
        raise
    # The laptop that creates the account (the first one) is its main laptop: only it can remove and restore the others.
    db.lv2_accounts.update_one({'_id': account['_id'], 'main_laptop_id': {'$exists': False}}, {'$set': {'main_laptop_id': laptop_id}})
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'laptop_activated', 'laptop_id': laptop_id,
                             'reference': block_reference})
    if notify:
        try:
            notify(account, db.lv2_laptops.find_one({'_id': laptop_id}), now)
        except Exception:
            pass
    return db.lv2_laptops.find_one({'_id': laptop_id}), created


def clear_laptop_lock(db, laptop_id, now):
    """Owner of the business (admin) lets a locked laptop work again. It is moved to a payment that still counts when it next
    signs in, and costs no place."""
    laptop = db.lv2_laptops.find_one_and_update(
        {'_id': laptop_id, 'locked_at': {'$ne': None, '$exists': True}},
        {'$set': {'block': None}, '$unset': {'locked_at': '', 'locked_reason': '', 'locked_block': ''}})
    if laptop is None:
        raise V2Error('That laptop is not locked.', 404)
    db.lv2_audit.insert_one({'at': now, 'account_id': laptop['account_id'], 'event': 'laptop_lock_cleared', 'laptop_id': laptop_id})
    return laptop


def clean_label(text):
    """A laptop's display name: the Windows computer name and model the app reports. Plain text only, 60 characters."""
    cleaned = ''.join(ch for ch in str(text or '') if ch.isprintable())
    return ' '.join(cleaned.split())[:60]


def main_laptop_id(db, account_id):
    """The main laptop of an account. Accounts made before this rule existed use their earliest laptop that still works."""
    account = db.lv2_accounts.find_one({'_id': account_id}) or {}
    if account.get('main_laptop_id'):
        return account['main_laptop_id']
    laptops = sorted(db.lv2_laptops.find({'account_id': account_id}), key=lambda d: d['first_seen'])
    pick = next((d for d in laptops if not d.get('removed_at') and not d.get('locked_at')), laptops[0] if laptops else None)
    if pick is None:
        return None
    db.lv2_accounts.update_one({'_id': account_id, 'main_laptop_id': {'$exists': False}}, {'$set': {'main_laptop_id': pick['_id']}})
    return (db.lv2_accounts.find_one({'_id': account_id}) or {}).get('main_laptop_id')


def settle_takeover(db, account_id, now, notify=None):
    """Completes a main-laptop takeover whose wait is over. Safe to call as often as you like. Returns the account."""
    account = db.lv2_accounts.find_one({'_id': account_id})
    pending = (account or {}).get('main_takeover')
    if not pending or pending['ready_at'] > now:
        return account
    taken = db.lv2_accounts.find_one_and_update(
        {'_id': account_id, 'main_takeover.laptop_id': pending['laptop_id']}, {'$unset': {'main_takeover': ''}})
    if taken is None:
        return db.lv2_accounts.find_one({'_id': account_id})
    laptop = db.lv2_laptops.find_one({'_id': pending['laptop_id'], 'account_id': account_id})
    if laptop and not laptop.get('removed_at') and not laptop.get('locked_at'):
        db.lv2_accounts.update_one({'_id': account_id}, {'$set': {'main_laptop_id': laptop['_id']}})
        db.lv2_audit.insert_one({'at': now, 'account_id': account_id, 'event': 'main_laptop_taken_over', 'laptop_id': laptop['_id']})
        if notify:
            try:
                notify(account, 'taken_over', laptop.get('label') or 'a laptop', now)
            except Exception:
                pass
    return db.lv2_accounts.find_one({'_id': account_id})


def require_main(db, account, laptop, now, notify=None):
    """Only the main laptop may remove or restore other laptops. Returns the fresh account."""
    fresh = settle_takeover(db, account['_id'], now, notify)
    if main_laptop_id(db, account['_id']) != laptop['_id']:
        raise V2Error('Only the main laptop of this account can do that. On this laptop you can ask to become the main laptop '
                      'from My Account.', 403, 'not_main')
    return fresh


def remove_laptop_as(db, account, caller, laptop_id, now, notify=None):
    require_main(db, account, caller, now, notify)
    if main_laptop_id(db, account['_id']) == laptop_id:
        raise V2Error('The main laptop cannot be removed. Make another laptop the main laptop first.', 409, 'main_laptop')
    remove_laptop(db, account['_id'], laptop_id, now)


def restore_laptop_as(db, account, caller, laptop_id, now, notify=None):
    require_main(db, account, caller, now, notify)
    restore_laptop(db, account['_id'], laptop_id, now)


def request_main_takeover(db, account, laptop, now, notify=None):
    """A laptop that is not the main laptop asks to become it. Nothing changes until the wait is over; the owner is emailed
    straight away and the main laptop can cancel."""
    fresh = settle_takeover(db, account['_id'], now, notify)
    mid = main_laptop_id(db, account['_id'])
    fresh = db.lv2_accounts.find_one({'_id': account['_id']})
    if mid == laptop['_id']:
        raise V2Error('This is already the main laptop.', 409, 'already_main')
    pending = fresh.get('main_takeover')
    if pending and pending['laptop_id'] == laptop['_id']:
        return pending
    if pending:
        raise V2Error('Another laptop has already asked to become the main laptop. Please wait for that to finish or be cancelled.',
                      409, 'takeover_pending')
    if fresh.get('main_takeover_blocked_until') and fresh['main_takeover_blocked_until'] > now:
        raise V2Error('A request was cancelled recently. Please try again later.', 429, 'takeover_cooldown')
    pending = {'laptop_id': laptop['_id'], 'label': laptop.get('label') or 'a laptop', 'requested_at': now, 'ready_at': now + MAIN_TAKEOVER_DELAY}
    db.lv2_accounts.update_one({'_id': account['_id'], 'main_takeover': {'$exists': False}}, {'$set': {'main_takeover': pending}})
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'main_takeover_requested', 'laptop_id': laptop['_id']})
    if notify:
        try:
            notify(fresh, 'requested', pending['label'], pending['ready_at'])
        except Exception:
            pass
    return pending


def cancel_main_takeover(db, account, caller, now, notify=None):
    require_main(db, account, caller, now, notify)
    cancelled = db.lv2_accounts.find_one_and_update(
        {'_id': account['_id'], 'main_takeover': {'$exists': True}},
        {'$unset': {'main_takeover': ''}, '$set': {'main_takeover_blocked_until': now + MAIN_TAKEOVER_COOLDOWN}})
    if cancelled is None:
        raise V2Error('Nothing is waiting to be cancelled.', 404, 'no_takeover')
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'main_takeover_cancelled'})


def hand_over_main(db, account, caller, target_id, now, notify=None):
    """The main laptop gives the role to another working laptop on the account, at once."""
    require_main(db, account, caller, now, notify)
    target = db.lv2_laptops.find_one({'_id': str(target_id or ''), 'account_id': account['_id']})
    if not target or target.get('removed_at') or target.get('locked_at'):
        raise V2Error('That laptop is not available to become the main laptop.', 404, 'bad_target')
    if target['_id'] == caller['_id']:
        raise V2Error('This is already the main laptop.', 409, 'already_main')
    db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'main_laptop_id': target['_id']}, '$unset': {'main_takeover': ''}})
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'main_laptop_handed_over', 'laptop_id': target['_id']})
    if notify:
        try:
            notify(account, 'handed_over', target.get('label') or 'a laptop', now)
        except Exception:
            pass


def remove_laptop(db, account_id, laptop_id, now):
    """Stops a laptop working. It does not give its place back, and the laptop is still remembered as one the account has used."""
    laptop = db.lv2_laptops.find_one_and_update(
        {'_id': laptop_id, 'account_id': account_id, 'removed_at': None}, {'$set': {'removed_at': now}})
    if laptop is None:
        raise V2Error('That laptop is not on this account.', 404)
    db.lv2_audit.insert_one({'at': now, 'account_id': account_id, 'event': 'laptop_removed', 'laptop_id': laptop_id})


def restore_laptop(db, account_id, laptop_id, now):
    """Owner undoes a removal (for example the wrong laptop was removed). Costs no new place: the laptop is already known."""
    laptop = db.lv2_laptops.find_one_and_update(
        {'_id': laptop_id, 'account_id': account_id, 'removed_at': {'$ne': None}}, {'$set': {'removed_at': None, 'restored_at': now}})
    if laptop is None:
        raise V2Error('That laptop is not on the removed list.', 404)
    db.lv2_audit.insert_one({'at': now, 'account_id': account_id, 'event': 'laptop_restored', 'laptop_id': laptop_id})


def list_laptops(db, account_id):
    return [d for d in db.lv2_laptops.find({'account_id': account_id}) if not d.get('removed_at')]


def list_removed_laptops(db, account_id):
    return [d for d in db.lv2_laptops.find({'account_id': account_id}) if d.get('removed_at')]


def account_flags(db, account, now):
    """Early warnings for the dashboard. They never block anything; the hard limit does that."""
    everything = list(db.lv2_laptops.find({'account_id': account['_id']}))       # removed ones still count
    new_week = sum(1 for d in everything if d['first_seen'] >= now - dt.timedelta(days=7))
    flags = []
    if new_week > FLAG_NEW_LAPTOPS_7D:
        flags.append('%d new laptops in 7 days' % new_week)
    used = places_summary(db, account['_id'], now)['places_used']
    if used >= FLAG_TOTAL_LAPTOPS:
        flags.append('%d new-laptop places used in current payments' % used)
    locked = sum(1 for d in everything if d.get('locked_at'))
    if locked:
        flags.append('%d laptops locked (payment reversed)' % locked)
    if account.get('main_takeover'):
        flags.append('main laptop change waiting')
    return flags


# ------------------------------------------------------------------ licence file
def _encode(payload):
    return json.dumps(payload, sort_keys=True, separators=(',', ':')).encode('utf-8')


def fingerprint_digests(laptop_id, raw_components):
    """Digests of this laptop's hardware parts, written INTO the signed licence. The desktop app recomputes them
    from the machine it is running on, so a licence file copied to another laptop stops working there, offline.
    No secret is needed: each digest also mixes in the laptop id, so it is useless for anything else."""
    raw = raw_components if isinstance(raw_components, dict) else {}
    digests = {}
    for name in COMPONENT_NAMES:
        value = _usable(raw.get(name))
        if value:
            digests[name] = hashlib.sha256(('lv2fp|%s|%s|%s' % (laptop_id, name, value)).encode('utf-8')).hexdigest()[:32]
    install = str(raw.get('install_id') or '').strip().lower()
    if len(install) >= 16:
        digests['install_id'] = hashlib.sha256(('lv2fp|%s|install_id|%s' % (laptop_id, install)).encode('utf-8')).hexdigest()[:32]
    return digests


def issue_licence(account, laptop, private_key, now, raw_components=None, end=None, plan_until=None):
    end = end or licence_end(account)
    plan_until = plan_until or account.get('access_until')
    if account.get('status') != 'active' or end is None or end <= now:
        raise V2Error('Your plan has ended. Please renew to keep using LaptopSeal.', 402, 'expired',
                      {'access_until': iso(account.get('access_until'))})
    payload = {'version': 2, 'purpose': PURPOSE, 'account_id': account['_id'], 'laptop_id': laptop['_id'],
               'issued_at': iso(now), 'valid_until': iso(end),
               # What the customer paid for. valid_until can run up to 24 hours longer (the card retry margin),
               # so the app shows plan_until to people and uses valid_until only to decide when to lock.
               'plan_until': iso(plan_until)}
    if raw_components is not None:
        payload['fp'] = fingerprint_digests(laptop['_id'], raw_components)
    return {'payload': payload, 'signature': base64.urlsafe_b64encode(private_key.sign(_encode(payload))).decode('ascii')}


def licence_for(db, account, laptop, private_key, now, raw_components=None):
    """The signed licence for ONE laptop. It lasts until the end of the payment this laptop is tied to."""
    if 'block' not in laptop:
        return issue_licence(account, laptop, private_key, now, raw_components)
    end = laptop_licence_end(db, account, laptop)
    if end is None or end <= now:
        raise V2Error("This laptop's payment period has ended. Open LaptopSeal and sign in again to keep using it.", 402, 'block_ended',
                      {'access_until': iso(account.get('access_until'))})
    block = db.lv2_payments.find_one({'reference': laptop['block']})
    return issue_licence(account, laptop, private_key, now, raw_components, end=end, plan_until=block['period_end'])


def verify_licence(licence, public_key, now, laptop_id=None):
    """What the desktop app does offline. Returns the payload, or None if it is not valid right now."""
    try:
        payload, signature = licence['payload'], base64.urlsafe_b64decode(licence['signature'])
        public_key.verify(signature, _encode(payload))
        if payload.get('purpose') != PURPOSE or payload.get('version') != 2:
            return None
        if laptop_id is not None and payload.get('laptop_id') != laptop_id:
            return None
        valid_until = dt.datetime.strptime(payload['valid_until'], '%Y-%m-%dT%H:%M:%SZ')
        return payload if valid_until > now else None
    except Exception:
        return None


def licence_session(db, licence, public_key, now, ignore_expiry=False):
    """Account + laptop behind a presented licence. Used by refresh and account calls."""
    probe_now = now if not ignore_expiry else dt.datetime(2000, 1, 1)
    payload = verify_licence(licence or {}, public_key, probe_now)
    if payload is None:
        raise V2Error('This licence is not valid. Please sign in again.', 401, 'bad_licence')
    account = db.lv2_accounts.find_one({'_id': payload['account_id']})
    laptop = db.lv2_laptops.find_one({'_id': payload['laptop_id'], 'account_id': payload['account_id']})
    if not account or not laptop or laptop.get('removed_at'):
        raise V2Error('This laptop is no longer on the account. Please sign in again.', 401, 'removed')
    if laptop.get('locked_at'):
        raise V2Error('This laptop is locked because a payment it was activated with was reversed. Please contact support.',
                      401, 'laptop_locked')
    return account, laptop


def sign_in(db, identifier, pin, raw_components, private_key, now, notify=None, app_version=None, label=None):
    _sign_in_refusal(db, identifier, now)
    account = find_account(db, identifier)
    if account is None or account.get('status') != 'active':
        _dummy_check(pin)
        record_failure(db, identifier, now)
        raise V2Error('Those sign-in details are not correct.', 401, 'bad_login')
    if not check_pin(account['pin_hash'], pin):
        record_failure(db, identifier, now)
        raise V2Error('Those sign-in details are not correct.', 401, 'bad_login')
    record_success(db, identifier)
    end = licence_end(account)
    if end is None or end <= now:
        raise V2Error('Your plan has ended. Please renew to keep using LaptopSeal.', 402, 'expired',
                      {'access_until': iso(account.get('access_until'))})
    laptop, _new = activate_laptop(db, account, raw_components, now, label, app_version, notify)
    return account, laptop, licence_for(db, account, laptop, private_key, now, raw_components)


def refresh_licence(db, licence, raw_components, private_key, now, app_version=None, label=None):
    """Background renewal of a laptop's licence. Needs the old licence and the laptop itself, not the code."""
    account, laptop = licence_session(db, licence, private_key.public_key(), now, ignore_expiry=True)
    parts, install_hash = normalise_components(raw_components)
    if not _same_laptop(laptop, parts, install_hash):
        raise V2Error('This licence belongs to a different laptop.', 401, 'wrong_laptop')
    changes = {'last_seen': now, 'app_version': app_version or laptop.get('app_version')}
    if label:
        changes['label'] = clean_label(label)
    db.lv2_laptops.update_one({'_id': laptop['_id']}, {'$set': changes})
    if ROLL_LAPTOPS_OVER_AUTOMATICALLY:
        laptop = move_to_later_payment(db, account['_id'], laptop, now)
    return account, laptop, licence_for(db, account, laptop, private_key, now, raw_components)


# ------------------------------------------------------------------ pin management
def verify_account_pin(db, identifier, pin, now):
    _sign_in_refusal(db, identifier, now)
    account = find_account(db, identifier)
    ok = bool(account) and account.get('status') == 'active' and check_pin(account['pin_hash'], pin)
    if account is None:
        _dummy_check(pin)
    if not ok:
        record_failure(db, identifier, now)
        raise V2Error('Those sign-in details are not correct.', 401, 'bad_login')
    record_success(db, identifier)
    return account


def change_pin(db, account, new_pin, now):
    problem = pin_problem(new_pin)
    if problem:
        raise V2Error(problem)
    db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'pin_hash': hash_pin(new_pin), 'pin_changed_at': now},
                                                          '$unset': {'main_takeover': ''}})
    clear_attempts(db, account['email'], account['phone'])
    db.lv2_audit.insert_one({'at': now, 'account_id': account['_id'], 'event': 'pin_changed'})


def start_pin_reset(db, identifier, now, send_code):
    """Always looks the same from outside. Only a real account gets an email."""
    account = find_account(db, identifier)
    if account is None or account.get('status') != 'active':
        return
    previous = db.lv2_resets.find_one({'_id': account['_id']})
    if previous and now - previous.get('issued_at', now - RESET_COOLDOWN) < RESET_COOLDOWN:
        return                                                  # one email a minute at most, whoever is asking
    if not rate_ok(db, 'reset-account', account['_id'], RESET_EMAILS_PER_HOUR, dt.timedelta(hours=1), now):
        return                                                  # and five an hour: the customer's inbox is protected
    code = '%06d' % secrets.randbelow(1000000)
    db.lv2_resets.replace_one({'_id': account['_id']}, {
        '_id': account['_id'], 'code_hash': _digest('reset', account['_id'], code), 'tries': 0, 'issued_at': now,
        'expires_at': now + dt.timedelta(minutes=15)}, upsert=True)
    send_code(account, code)


def confirm_pin_reset(db, identifier, code, new_pin, now):
    problem = pin_problem(new_pin)
    if problem:
        raise V2Error(problem)
    account = find_account(db, identifier)
    doc = db.lv2_resets.find_one({'_id': account['_id']}) if account else None
    if not doc or doc['expires_at'] <= now or doc['tries'] >= 5:
        raise V2Error('That reset code is not valid. Please ask for a new one.', 400, 'bad_reset')
    if not hmac.compare_digest(doc['code_hash'], _digest('reset', account['_id'], str(code or '').strip())):
        db.lv2_resets.update_one({'_id': account['_id']}, {'$inc': {'tries': 1}})
        raise V2Error('That reset code is not valid. Please ask for a new one.', 400, 'bad_reset')
    db.lv2_resets.delete_one({'_id': account['_id']})
    change_pin(db, account, new_pin, now)


# ------------------------------------------------------------------ usage data
def accept_usage(db, laptop, events, now):
    """Stores uploaded check events. Safe to upload the same batch twice."""
    if not isinstance(events, list):
        raise V2Error('Nothing to store.')
    stored = 0
    for event in events[:USAGE_BATCH_LIMIT]:
        if not isinstance(event, dict):
            continue
        event_id, check = str(event.get('id') or '')[:64], str(event.get('check') or '')[:60]
        if not event_id or not check:
            continue
        try:
            happened = dt.datetime.strptime(str(event.get('at')), '%Y-%m-%dT%H:%M:%SZ')
        except ValueError:
            happened = now
        try:
            db.lv2_usage.insert_one({'laptop_id': laptop['_id'], 'account_id': laptop['account_id'], 'event_id': event_id,
                                     'check': check, 'at': min(happened, now), 'app_version': str(event.get('version') or '')[:20],
                                     'received_at': now})
            stored += 1
        except DuplicateKeyError:
            continue
    return stored
