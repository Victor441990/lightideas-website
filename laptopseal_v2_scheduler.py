"""LaptopSeal 2.0 renewals (Phase 3): card re-charges with retries, bank-transfer reminders, a heartbeat.

An outside timer calls the website every few minutes (see laptopseal_v2_api: /api/v2/internal/run-renewals).
Everything here is safe to repeat, and safe if two runs overlap:
  * a card is charged at the moment a paid period ends, then retried at +2, +6, +12 and +24 hours;
  * every attempt has its own reference and is written down BEFORE the card is charged, so a crash or a lost reply can
    be checked with Paystack afterwards instead of charging twice;
  * a "lease" lets only one run work on an account's renewal at a time;
  * nobody is charged if they paid some other way, turned automatic renewal off, or their plan was already extended;
  * with charging switched off (the default) nothing is ever charged: the run only reports what it WOULD do.
"""
import datetime as dt
import html
from pymongo.errors import DuplicateKeyError

import laptopseal_v2 as v2

RETRY_OFFSETS = (dt.timedelta(0), dt.timedelta(hours=2), dt.timedelta(hours=6), dt.timedelta(hours=12), dt.timedelta(hours=24))
CATCH_UP_LIMIT = dt.timedelta(days=7)          # after a long outage, still try for a week; after that the plan has simply lapsed
LEASE = dt.timedelta(minutes=5)
MIN_RETRY_GAP = dt.timedelta(minutes=30)
IN_FLIGHT_GRACE = dt.timedelta(minutes=10)       # a charge started this recently may simply not be visible to Paystack yet
REMINDER_DAYS = (5, 3, 1, 0)                    # days before the plan ends, and on the day
STALE_REMINDER = dt.timedelta(hours=30)         # a reminder this long overdue is skipped, not sent late
HEALTHY_WITHIN = dt.timedelta(minutes=15)
NEEDS_CUSTOMER = {'send_otp', 'send_pin', 'send_phone', 'send_birthday', 'send_address', 'open_url', 'pay_offline', 'requery'}
STILL_RUNNING = {'pending', 'ongoing', 'queued', 'processing'}


def _lagos(moment):
    return (moment + dt.timedelta(hours=1)).strftime('%d %b %Y, %I:%M %p') + ' (Lagos time)'


def _day(moment):
    return (moment + dt.timedelta(hours=1)).strftime('%d %b %Y')


def _mail(send_email, account, subject, text):
    """Emails never decide anything: a failed email changes nothing else."""
    try:
        send_email(account['email'], subject, '<p>' + html.escape(text).replace('\n', '<br>') + '</p>', text)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ the emails (plain words)
def card_paid_text(account, tx_paid_at, new_end):
    return ('Thank you. We charged your card N2,000 for another 30 days of LaptopSeal.\n\nPaid: %s\nYour plan now runs until: %s\n\n'
            'You can turn automatic renewal off any time in LaptopSeal, under License.' % (_lagos(tx_paid_at), _day(new_end)))


def card_failed_text(account, reason, next_at):
    return ('We could not charge your card N2,000 for your LaptopSeal renewal (%s).\n\nWe will try again at about %s. '
            'Nothing is needed from you if the card can be charged then.\n\nTo be sure, you can also open LaptopSeal, go to License and pay for '
            'another 30 days yourself.' % (reason, _lagos(next_at)))


def card_gave_up_text(account, lock_at):
    return ('We tried several times but could not charge your card N2,000 for your LaptopSeal renewal.\n\nYour laptops will stop being unlocked at '
            'about %s. To keep going, open LaptopSeal, go to License and pay for another 30 days (by card or bank transfer). '
            'Your account and laptops are kept, and everything unlocks again as soon as you pay.' % _lagos(lock_at))


def reminder_text(account, end, days, link):
    when = ('today' if days == 0 else 'in %d day%s' % (days, '' if days == 1 else 's'))
    how = ('Pay here (bank transfer or card): %s\n\nOr open LaptopSeal, go to License and pay for another 30 days.' % link
           if link else 'Open LaptopSeal, go to License and pay for another 30 days.')
    return ('Your LaptopSeal plan ends %s (%s).\n\n%s\n\nWhen the payment is confirmed your laptops carry on. A laptop that has been '
            'offline only picks this up the next time it connects to the internet.' % (when, _lagos(end), how))


def ended_text(account, link):
    how = ('Pay here (bank transfer or card): %s\n\nOr open LaptopSeal, go to License.' % link if link else 'Open LaptopSeal and go to License.')
    return ('Your LaptopSeal plan has ended, so the paid checks are locked. The Battery module is still free.\n\n%s\n\n'
            'Your account and laptops are kept, and everything unlocks again as soon as you pay.' % how)


# ------------------------------------------------------------------ card renewals
def _attempt_reference(account, cycle_end, number):
    return 'lv2-renew-%s-%d-%d' % (account['_id'].replace('acct_', ''), int(cycle_end.replace(tzinfo=dt.timezone.utc).timestamp()), number)


def _renewal_tx_ok(tx, reference, account):
    """A renewal payment is real only if it is successful, exactly priced, for this reference and this customer."""
    return (tx.get('status') == 'success' and tx.get('reference') == reference and tx.get('amount') == v2.PRICE_KOBO
            and str(tx.get('currency') or 'NGN').upper() == 'NGN'
            and v2.normalise_email((tx.get('customer') or {}).get('email')) == account['email'])


def _finish_success(db, account, tx, doc, now, send_email, summary):
    v2.record_payment(db, account, tx, 'renewal', now)
    fresh = db.lv2_accounts.find_one({'_id': account['_id']})
    db.lv2_renewals.update_one({'_id': doc['_id']}, {'$set': {'state': 'done', 'done_at': now}})
    db.lv2_accounts.update_one({'_id': account['_id']}, {'$unset': {'renewal_failed_at': ''}})
    summary['charged'] += 1
    _mail(send_email, fresh, 'Your LaptopSeal plan was renewed',
          card_paid_text(fresh, v2._parse_paid_at(tx.get('paid_at'), now), fresh['access_until']))


def _resolve_unknown_attempts(db, account, doc, now, paystack, send_email, summary):
    """Ask Paystack what really happened to any attempt whose answer we never saw.
    Returns 'paid' (one turned out paid), ('failed', attempt_number, reason), 'waiting' (still cannot tell, so we
    must NOT charge again), or None (nothing was unclear)."""
    outcome = None
    for attempt in doc.get('attempts', []):
        if attempt.get('status') not in ('unknown', 'started'):
            continue
        if attempt.get('status') == 'started' and now - attempt['at'] < IN_FLIGHT_GRACE:
            outcome = outcome or 'waiting'                             # probably still being charged right now
            continue
        try:
            tx = paystack.verify(attempt['ref'])
        except Exception:
            outcome = outcome or 'waiting'
            continue                                                   # still cannot tell: try again next run
        if _renewal_tx_ok(tx, attempt['ref'], account):
            _set_attempt(db, doc['_id'], attempt['ref'], 'success', 'found paid when checked')
            _finish_success(db, account, tx, doc, now, send_email, summary)
            return 'paid'
        if tx.get('status') in ('failed', 'abandoned', 'reversed'):
            reason = str(tx.get('gateway_response') or 'the card was not charged')[:80]
            _set_attempt(db, doc['_id'], attempt['ref'], 'failed', reason)
            outcome = ('failed', attempt['n'], reason)
        else:
            outcome = outcome or 'waiting'                             # Paystack says it is still in progress
    return outcome


def _set_attempt(db, doc_id, reference, status, reason):
    db.lv2_renewals.update_one({'_id': doc_id, 'attempts.ref': reference},
                               {'$set': {'attempts.$.status': status, 'attempts.$.reason': reason}})


def _failure(db, account, doc, number, reason, now, send_email, summary):
    """Counts a failed attempt, emails the customer, and schedules the next try or gives up."""
    if number < len(RETRY_OFFSETS):
        next_at = max(doc['cycle_end'] + RETRY_OFFSETS[number], now + MIN_RETRY_GAP)
        db.lv2_renewals.update_one({'_id': doc['_id']}, {'$set': {'state': 'retrying', 'next_at': next_at}})
        summary['failed'] += 1
        _mail(send_email, account, 'We could not renew your LaptopSeal plan yet', card_failed_text(account, reason, next_at))
    else:
        db.lv2_renewals.update_one({'_id': doc['_id']}, {'$set': {'state': 'failed', 'failed_at': now}})
        db.lv2_accounts.update_one({'_id': account['_id']}, {'$set': {'renewal_failed_at': now}})
        summary['gave_up'] += 1
        _mail(send_email, account, 'Your LaptopSeal plan could not be renewed',
              card_gave_up_text(account, v2.licence_end(account) or now))


def _run_card_cycle(db, account, cycle_end, now, paystack, send_email, charging, summary):
    cycle_id = '%s|%s' % (account['_id'], v2.iso(cycle_end))
    db.lv2_renewals.update_one({'_id': cycle_id}, {'$setOnInsert': {
        'account_id': account['_id'], 'cycle_end': cycle_end, 'attempts': [], 'state': 'due', 'created_at': now,
        'next_at': cycle_end + RETRY_OFFSETS[0], 'lease_until': None}}, upsert=True)
    doc = db.lv2_renewals.find_one_and_update(
        {'_id': cycle_id, 'state': {'$in': ['due', 'retrying']}, 'next_at': {'$lte': now},
         '$or': [{'lease_until': None}, {'lease_until': {'$lte': now}}]},
        {'$set': {'lease_until': now + LEASE}}, return_document=True)
    if doc is None:
        return                                                        # not time yet, finished, or another run has it
    try:
        account = db.lv2_accounts.find_one({'_id': account['_id']})
        resolved = _resolve_unknown_attempts(db, account, doc, now, paystack, send_email, summary)
        if resolved == 'paid':
            return
        doc = db.lv2_renewals.find_one({'_id': cycle_id})
        if resolved == 'waiting':
            # An earlier attempt may or may not have charged the card. Never charge again until we know.
            db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'next_at': now + MIN_RETRY_GAP}})
            summary['unclear'] += 1
            return
        if isinstance(resolved, tuple):
            # It turned out not to have been charged. That counts as a failed try, on the normal schedule.
            _failure(db, account, doc, resolved[1], resolved[2], now, send_email, summary)
            return
        if account.get('access_until') and account['access_until'] > cycle_end:
            db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'state': 'superseded'}})    # they paid another way
            return
        token = v2.card_token(account)
        if not account.get('auto_renew') or token is None:
            db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'state': 'cancelled'}})
            return
        number = len(doc['attempts']) + 1
        if number > len(RETRY_OFFSETS):
            _failure(db, account, doc, number, 'all tries used', now, send_email, summary)
            return
        if not charging:
            summary['would_charge'] += 1               # report only: change NOTHING, so switching charging on later is exact
            return
        reference = _attempt_reference(account, cycle_end, number)
        # Written down BEFORE the card is charged: if we crash or never see the reply, the next run can ask Paystack.
        db.lv2_renewals.update_one({'_id': cycle_id}, {'$push': {'attempts': {'ref': reference, 'n': number, 'at': now, 'status': 'started'}}})
        try:
            data = paystack.charge_authorization(account['email'], v2.PRICE_KOBO, token, reference,
                                                 {'product': 'laptopseal_v2', 'account_id': account['_id'], 'kind': 'renewal'})
        except Exception as error:
            _set_attempt(db, cycle_id, reference, 'unknown', 'no clear answer: %s' % type(error).__name__)
            db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'next_at': now + MIN_RETRY_GAP}})
            summary['unclear'] += 1
            return
        status = str(data.get('status') or '').lower()
        if status == 'success':
            try:
                tx = paystack.verify(reference)                        # never trust the first reply alone
            except Exception:
                _set_attempt(db, cycle_id, reference, 'unknown', 'charged, confirmation pending')
                db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'next_at': now + MIN_RETRY_GAP}})
                summary['unclear'] += 1
                return
            if _renewal_tx_ok(tx, reference, account):
                _set_attempt(db, cycle_id, reference, 'success', 'charged')
                _finish_success(db, account, tx, doc, now, send_email, summary)
                return
            _set_attempt(db, cycle_id, reference, 'failed', 'payment did not match what we asked for')
            _failure(db, account, doc, number, 'the payment could not be confirmed', now, send_email, summary)
            return
        if status in STILL_RUNNING:
            _set_attempt(db, cycle_id, reference, 'unknown', 'still processing')
            db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'next_at': now + MIN_RETRY_GAP}})
            summary['unclear'] += 1
            return
        reason = ('your bank wants you to approve the payment yourself' if status in NEEDS_CUSTOMER
                  else (str(data.get('gateway_response') or 'the card was declined')[:80]))
        _set_attempt(db, cycle_id, reference, 'failed', reason)
        _failure(db, account, doc, number, reason, now, send_email, summary)
    finally:
        db.lv2_renewals.update_one({'_id': cycle_id}, {'$set': {'lease_until': None}})


# ------------------------------------------------------------------ bank-transfer reminders
def _is_automatic(account):
    return bool(account.get('auto_renew')) and v2.card_token(account) is not None


def _run_reminders(db, account, now, send_email, make_link, summary):
    end = account['access_until']
    due = []
    for days in REMINDER_DAYS:
        at = end - dt.timedelta(days=days)
        if now >= at:
            due.append((days, at))
    if due:
        newest_days, newest_at = due[-1]
        for days, at in due:
            kind = 'd%d' % days
            key = '%s|%s|%s' % (account['_id'], v2.iso(end), kind)
            sent_now = (days == newest_days and now - newest_at <= STALE_REMINDER)
            try:
                db.lv2_reminders.insert_one({'_id': key, 'account_id': account['_id'], 'kind': kind, 'at': now,
                                             'sent': sent_now})
            except DuplicateKeyError:
                continue
            if sent_now:
                link = _safe_link(make_link, account, now)
                _mail(send_email, account, 'Your LaptopSeal plan ends %s' % ('today' if days == 0 else 'in %d day%s' % (days, '' if days == 1 else 's')),
                      reminder_text(account, end, days, link))
                summary['reminders'] += 1
    if now >= end + dt.timedelta(hours=1) and now - end <= dt.timedelta(days=3):
        key = '%s|%s|ended' % (account['_id'], v2.iso(end))
        try:
            db.lv2_reminders.insert_one({'_id': key, 'account_id': account['_id'], 'kind': 'ended', 'at': now, 'sent': True})
        except DuplicateKeyError:
            return
        _mail(send_email, account, 'Your LaptopSeal plan has ended', ended_text(account, _safe_link(make_link, account, now)))
        summary['reminders'] += 1


def _safe_link(make_link, account, now):
    if make_link is None:
        return None
    try:
        return make_link(account, now)
    except Exception:
        return None


# ------------------------------------------------------------------ the run
def run_renewals(db, paystack, send_email, now, charging_enabled=False, make_link=None):
    """One pass. Returns counts. Never raises for one customer's problem: that customer is skipped and counted."""
    summary = {'charged': 0, 'failed': 0, 'gave_up': 0, 'unclear': 0, 'would_charge': 0, 'reminders': 0, 'errors': 0,
               'charging_enabled': bool(charging_enabled)}
    for account in list(db.lv2_accounts.find({'status': 'active', 'access_until': {'$ne': None}})):
        try:
            end = account['access_until']
            if _is_automatic(account):
                if end <= now and now - end <= CATCH_UP_LIMIT:
                    _run_card_cycle(db, account, end, now, paystack, send_email, charging_enabled, summary)
                elif end > now:
                    # Their plan was extended (they paid another way): any renewal still open for an older period is moot.
                    db.lv2_renewals.update_many({'account_id': account['_id'], 'state': {'$in': ['due', 'retrying']},
                                                 'cycle_end': {'$lt': end}}, {'$set': {'state': 'superseded'}})
            else:
                # Not automatic (bank transfer, or auto-renew switched off): close any renewal that was still open for
                # this account, so it can never be charged, then remind them instead.
                db.lv2_renewals.update_many({'account_id': account['_id'], 'state': {'$in': ['due', 'retrying']}},
                                            {'$set': {'state': 'cancelled'}})
                if now - end <= dt.timedelta(days=3):
                    _run_reminders(db, account, now, send_email, make_link, summary)
        except Exception:
            summary['errors'] += 1
    db.lv2_scheduler.replace_one({'_id': 'last_run'}, {'_id': 'last_run', 'at': now, 'summary': summary}, upsert=True)
    return summary


def scheduler_status(db, now):
    """For the admin dashboard: has the outside timer called us recently?"""
    doc = db.lv2_scheduler.find_one({'_id': 'last_run'})
    if not doc:
        return {'healthy': False, 'last_run': None, 'minutes_ago': None}
    age = now - doc['at']
    return {'healthy': age <= HEALTHY_WITHIN, 'last_run': v2.iso(doc['at']), 'minutes_ago': int(age.total_seconds() // 60),
            'summary': doc.get('summary')}


def ensure_indexes(db):
    db.lv2_scheduler.create_index('at', name='lv2_scheduler_at')
