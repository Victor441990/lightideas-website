"""LaptopSeal 2.0 renewals: card charges and retries, safety against double charging, reminders, heartbeat, refunds."""
import datetime as dt
import os
import unittest
from unittest import mock

import mongomock
from cryptography.fernet import Fernet

os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', 'test-pepper-for-unit-tests-only')
import laptopseal_v2 as v2  # noqa: E402
import laptopseal_v2_scheduler as sched  # noqa: E402

v2.PIN_ITERATIONS = 1000
NOW = dt.datetime(2026, 12, 9, 12, 0, 0)
H = dt.timedelta(hours=1)


class FakePaystack:
    """Scripted Paystack: each charge attempt gets the next scripted outcome."""

    def __init__(self, script=()):
        self.script, self.charges, self.verified, self.initialized = list(script), [], [], []
        self.now = NOW                           # the moment "the bank" takes the money: the test sets this
        self.results = {}                      # reference -> tx dict that verify() returns
        self.verify_breaks = False

    def charge_authorization(self, email, amount, code, reference, metadata):
        self.charges.append({'email': email, 'amount': amount, 'code': code, 'reference': reference, 'metadata': metadata})
        outcome = self.script.pop(0) if self.script else 'success'
        if isinstance(outcome, Exception):
            raise outcome
        status = {'success': 'success', 'decline': 'failed', 'otp': 'send_otp', 'pending': 'pending', 'ghost': 'success'}.get(outcome, outcome)
        if outcome in ('success', 'ghost'):
            self.results[reference] = self.tx(reference, email, amount, self.now)
        elif outcome == 'pending':
            self.results[reference] = {'status': 'ongoing', 'reference': reference}
        else:
            self.results[reference] = {'status': 'failed', 'reference': reference, 'gateway_response': 'Insufficient Funds'}
        return {'status': status, 'gateway_response': 'Insufficient Funds' if status == 'failed' else 'Approved', 'reference': reference}

    def verify(self, reference):
        self.verified.append(reference)
        if self.verify_breaks:
            raise RuntimeError('Paystack unreachable')
        return self.results.get(reference, {'status': 'abandoned', 'reference': reference})

    def initialize(self, email, amount, reference, channels, metadata):
        self.initialized.append((reference, channels))
        return {'authorization_url': 'https://checkout.paystack.com/' + reference}

    @staticmethod
    def tx(reference, email, amount, paid_at=None):
        return {'status': 'success', 'reference': reference, 'amount': amount, 'currency': 'NGN', 'channel': 'card',
                'paid_at': (paid_at or NOW).isoformat() + 'Z', 'customer': {'email': email},
                'authorization': {'authorization_code': 'AUTH_abc123', 'reusable': True, 'last4': '4081', 'brand': 'visa'}}


class Base(unittest.TestCase):
    def setUp(self):
        freeze = mock.patch('mongomock.utcnow', return_value=NOW)
        freeze.start()
        self.addCleanup(freeze.stop)
        patcher = mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_CARD_KEY': Fernet.generate_key().decode()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = mongomock.MongoClient()['sched_test']
        v2.ensure_indexes(self.db)
        self.mail, self.paystack = [], FakePaystack()

    def send(self, to, subject, html, text):
        self.mail.append((to, subject, text))
        return True

    def account(self, email='ada@example.com', phone='08031234567', channel='card', reusable=True, paid_at=NOW, auto_off=False):
        acct = v2.create_pending_account(self.db, 'Ada Obi', email, phone, '48213', paid_at)
        tx = FakePaystack.tx('first-' + acct['_id'], email, v2.PRICE_KOBO, paid_at)
        tx['metadata'] = {'product': 'laptopseal_v2', 'account_id': acct['_id']}
        tx['channel'], tx['authorization']['reusable'] = channel, reusable
        v2.record_payment(self.db, acct, tx, 'signup', paid_at)
        if auto_off:
            self.db.lv2_accounts.update_one({'_id': acct['_id']}, {'$set': {'auto_renew': False}})
        return self.db.lv2_accounts.find_one({'_id': acct['_id']})

    def go(self, now, charging=True, link=True, paystack=None):
        (paystack or self.paystack).now = now
        return sched.run_renewals(self.db, paystack or self.paystack, self.send, now, charging_enabled=charging,
                                  make_link=(lambda account, when: 'https://pay.example/' + account['_id']) if link else None)

    def end(self, account):
        return self.db.lv2_accounts.find_one({'_id': account['_id']})['access_until']

    def renewal(self, account, cycle_end):
        return self.db.lv2_renewals.find_one({'_id': '%s|%s' % (account['_id'], v2.iso(cycle_end))})


class CardRenewalTests(Base):
    def test_nothing_is_charged_before_the_period_ends(self):
        acct = self.account()
        self.go(NOW + dt.timedelta(days=29, hours=23))
        self.assertEqual(self.paystack.charges, [])

    def test_the_card_is_charged_once_when_the_period_ends_and_a_new_30_days_start_from_that_payment(self):
        acct = self.account()
        end = self.end(acct)
        summary = self.go(end + dt.timedelta(minutes=2))
        self.assertEqual((summary['charged'], len(self.paystack.charges)), (1, 1))
        charge = self.paystack.charges[0]
        self.assertEqual((charge['email'], charge['amount'], charge['code']), ('ada@example.com', 200000, 'AUTH_abc123'))   # the real token, decrypted
        self.assertEqual(charge['metadata']['account_id'], acct['_id'])
        self.assertEqual(self.db.lv2_payments.count_documents({}), 2)
        self.assertEqual(self.end(acct), end + dt.timedelta(minutes=2) + dt.timedelta(days=30))   # 30 days from the payment moment
        renewal = self.renewal(acct, end)
        self.assertEqual(renewal['state'], 'done')
        self.assertTrue(any('renewed' in m[1] for m in self.mail))

    def test_running_again_and_again_never_charges_twice(self):
        acct = self.account()
        end = self.end(acct)
        self.go(end + dt.timedelta(minutes=1))
        for minutes in (2, 5, 30, 600):
            self.go(end + dt.timedelta(minutes=minutes))
        self.assertEqual(len(self.paystack.charges), 1)

    def test_two_runs_at_the_same_moment_charge_once(self):
        acct = self.account()
        end = self.end(acct)
        # the first run claims the account and, while "inside" the charge, a second run arrives
        original = self.paystack.charge_authorization
        nested = []

        def overlapping(*args):
            nested.append(self.go(end + dt.timedelta(minutes=1)))                  # the other timer call, mid-charge
            return original(*args)
        self.paystack.charge_authorization = overlapping
        self.go(end + dt.timedelta(minutes=1))
        self.assertEqual(self.db.lv2_payments.count_documents({}), 2)
        self.assertEqual(len(self.paystack.charges), 1)
        # the overlapping run did not even look at this account: no confusion, no false failure, no email about one
        self.assertEqual((nested[0]['unclear'], nested[0]['failed'], nested[0]['charged']), (0, 0, 0))
        self.assertEqual([m for m in self.mail if 'could not renew' in m[1].lower()], [])

    def test_a_decline_is_emailed_and_retried_at_2_6_12_and_24_hours_then_given_up(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['decline'] * 5
        self.go(end)                                                               # attempt 1 at the end
        self.assertEqual(len(self.paystack.charges), 1)
        self.assertEqual(self.renewal(acct, end)['next_at'], end + 2 * H)
        self.go(end + 119 * dt.timedelta(minutes=1))                               # not yet
        self.assertEqual(len(self.paystack.charges), 1)
        self.go(end + 2 * H)
        self.assertEqual(len(self.paystack.charges), 2)
        self.assertEqual(self.renewal(acct, end)['next_at'], end + 6 * H)
        self.go(end + 6 * H)
        self.go(end + 12 * H)
        self.assertEqual(len(self.paystack.charges), 4)
        self.assertEqual(self.renewal(acct, end)['state'], 'retrying')
        failures = [m for m in self.mail if 'could not renew' in m[1].lower()]
        self.assertEqual(len(failures), 4)                                         # an email after each failure
        self.assertIn('try again', failures[0][2])
        self.go(end + 24 * H)
        self.assertEqual(len(self.paystack.charges), 5)
        self.assertEqual(self.renewal(acct, end)['state'], 'failed')
        self.assertTrue(any('could not be renewed' in m[1] for m in self.mail))     # and a final one
        self.assertIsNotNone(self.db.lv2_accounts.find_one({'_id': acct['_id']}).get('renewal_failed_at'))
        for extra in (30, 40, 100):                                                # and then never again
            self.go(end + extra * H)
        self.assertEqual(len(self.paystack.charges), 5)

    def test_the_references_are_all_different(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['decline'] * 5
        for offset in (0, 2, 6, 12, 24):
            self.go(end + offset * H)
        references = [c['reference'] for c in self.paystack.charges]
        self.assertEqual(len(set(references)), 5)
        self.assertTrue(all(r.startswith('lv2-renew-') for r in references))

    def test_success_on_the_third_try_stops_everything_and_starts_a_fresh_30_days_from_that_moment(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['decline', 'decline', 'success']
        self.go(end)
        self.go(end + 2 * H)
        third = end + 6 * H + dt.timedelta(minutes=3)
        self.paystack.script = ['success']
        self.go(third)
        self.assertEqual(self.renewal(acct, end)['state'], 'done')
        self.assertEqual(self.end(acct), third + dt.timedelta(days=30))
        count = len(self.paystack.charges)
        self.go(end + 12 * H)
        self.go(end + 24 * H)
        self.assertEqual(len(self.paystack.charges), count)

    def test_a_lost_reply_is_checked_with_paystack_and_never_charged_again_blindly(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = [OSError('connection dropped after sending')]
        self.go(end)
        attempt = self.renewal(acct, end)['attempts'][0]
        self.assertEqual(attempt['status'], 'unknown')
        # the card WAS charged but we never heard: Paystack knows
        self.paystack.results[attempt['ref']] = FakePaystack.tx(attempt['ref'], 'ada@example.com', 200000)
        self.go(end + 31 * dt.timedelta(minutes=1))
        self.assertEqual(len(self.paystack.charges), 1)                             # no second charge
        self.assertEqual(self.renewal(acct, end)['state'], 'done')
        self.assertEqual(self.db.lv2_payments.count_documents({}), 2)

    def test_if_paystack_cannot_be_reached_to_check_we_wait_instead_of_charging_again(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = [OSError('dropped')]
        self.go(end)
        self.paystack.verify_breaks = True
        for step in (31, 70, 130):
            summary = self.go(end + step * dt.timedelta(minutes=1))
            self.assertGreaterEqual(summary['unclear'], 1)
        self.assertEqual(len(self.paystack.charges), 1)                             # still just the one
        self.paystack.verify_breaks = False
        self.go(end + 200 * dt.timedelta(minutes=1))                               # Paystack says: that reference never existed
        self.assertEqual(self.renewal(acct, end)['attempts'][0]['status'], 'failed')
        self.assertEqual(self.renewal(acct, end)['state'], 'retrying')

    def test_a_lost_reply_that_turns_out_not_to_have_charged_counts_as_a_failed_try_on_the_normal_schedule(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = [OSError('dropped')]
        self.go(end)
        self.paystack.script = []
        self.go(end + 31 * dt.timedelta(minutes=1))                                # verify says abandoned
        self.assertEqual(len(self.paystack.charges), 1)                             # not immediately re-charged
        self.assertEqual(self.renewal(acct, end)['next_at'], end + 2 * H)
        self.go(end + 2 * H)
        self.assertEqual(len(self.paystack.charges), 2)

    def test_a_charge_that_is_still_processing_is_not_repeated(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['pending']
        self.go(end)
        self.go(end + 31 * dt.timedelta(minutes=1))
        self.go(end + 70 * dt.timedelta(minutes=1))
        self.assertEqual(len(self.paystack.charges), 1)

    def test_a_card_that_needs_the_customer_to_approve_is_treated_as_a_failure_with_a_clear_reason(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['otp']
        self.go(end)
        self.assertIn('approve the payment yourself', [m for m in self.mail if 'could not renew' in m[1].lower()][0][2])

    def test_a_payment_that_does_not_match_is_never_counted(self):
        acct = self.account()
        end = self.end(acct)
        original = self.paystack.charge_authorization

        def wrong_amount(email, amount, code, reference, metadata):
            result = original(email, amount, code, reference, metadata)
            self.paystack.results[reference]['amount'] = 100
            return result
        self.paystack.charge_authorization = wrong_amount
        self.go(end)
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)
        self.assertEqual(self.renewal(acct, end)['state'], 'retrying')

    def test_a_charge_that_was_in_flight_when_the_server_stopped_is_checked_later_not_judged_at_once(self):
        acct = self.account()
        end = self.end(acct)
        reference = sched._attempt_reference(acct, end, 1)
        self.db.lv2_renewals.insert_one({'_id': '%s|%s' % (acct['_id'], v2.iso(end)), 'account_id': acct['_id'], 'cycle_end': end,
                                         'attempts': [{'ref': reference, 'n': 1, 'at': end, 'status': 'started'}], 'state': 'due',
                                         'next_at': end, 'lease_until': None, 'created_at': end})
        self.paystack.results[reference] = FakePaystack.tx(reference, 'ada@example.com', 200000, end + dt.timedelta(minutes=1))
        summary = self.go(end + dt.timedelta(minutes=5))                            # too soon to judge
        self.assertEqual((summary['unclear'], summary['charged'], len(self.paystack.charges)), (1, 0, 0))
        self.assertEqual(self.paystack.verified, [])
        self.go(end + dt.timedelta(minutes=40))                                    # next look (after the 30 minute wait): it WAS charged
        self.assertEqual(self.renewal(acct, end)['state'], 'done')
        self.assertEqual(len(self.paystack.charges), 0)                             # and never charged a second time

    def test_a_manual_payment_during_the_retries_stops_them_and_closes_the_renewal(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['decline']
        self.go(end)
        tx = FakePaystack.tx('manual', 'ada@example.com', 200000, end + H)
        tx['metadata'] = {'product': 'laptopseal_v2', 'account_id': acct['_id']}
        v2.record_payment(self.db, acct, tx, 'renewal', end + H)
        self.go(end + 2 * H)
        self.go(end + 6 * H)
        self.assertEqual(len(self.paystack.charges), 1)                             # no further charge
        self.assertEqual(self.renewal(acct, end)['state'], 'superseded')

    def test_nobody_is_charged_if_they_paid_another_way_first(self):
        acct = self.account()
        end = self.end(acct)
        tx = FakePaystack.tx('manual-pay', 'ada@example.com', 200000, end - 3 * H)
        tx['metadata'] = {'product': 'laptopseal_v2', 'account_id': acct['_id']}
        v2.record_payment(self.db, acct, tx, 'renewal', end - 3 * H)                # an early manual payment
        self.go(end + dt.timedelta(minutes=2))
        self.assertEqual(self.paystack.charges, [])

    def test_turning_auto_renew_off_means_no_charge_even_at_the_last_minute(self):
        acct = self.account()
        end = self.end(acct)
        self.db.lv2_accounts.update_one({'_id': acct['_id']}, {'$set': {'auto_renew': False}})
        self.go(end + dt.timedelta(minutes=2))
        self.assertEqual(self.paystack.charges, [])

    def test_auto_renew_turned_off_between_retries_stops_the_retries(self):
        acct = self.account()
        end = self.end(acct)
        self.paystack.script = ['decline']
        self.go(end)
        self.db.lv2_accounts.update_one({'_id': acct['_id']}, {'$set': {'auto_renew': False}})
        self.go(end + 2 * H)
        self.assertEqual(len(self.paystack.charges), 1)
        self.assertEqual(self.renewal(acct, end)['state'], 'cancelled')

    def test_charging_switched_off_means_nothing_is_ever_charged_only_reported(self):
        acct = self.account()
        end = self.end(acct)
        summary = self.go(end + H, charging=False)
        self.assertEqual((summary['would_charge'], summary['charged'], summary['charging_enabled']), (1, 0, False))
        self.assertEqual(self.paystack.charges, [])
        self.assertEqual(self.db.lv2_payments.count_documents({}), 1)
        self.go(end + 3 * H, charging=False)
        self.assertEqual(self.paystack.charges, [])
        before = self.db.lv2_renewals.find_one({'account_id': acct['_id']})
        self.assertEqual(before['next_at'], end)                                    # report-only changed nothing at all
        self.assertEqual(before['attempts'], [])
        self.go(end + 3 * H + dt.timedelta(minutes=1), charging=True)               # switched on later: charges at once
        self.assertEqual(len(self.paystack.charges), 1)

    def test_after_a_very_long_outage_a_plan_that_lapsed_over_a_week_ago_is_left_alone(self):
        acct = self.account()
        end = self.end(acct)
        self.go(end + dt.timedelta(days=8))
        self.assertEqual(self.paystack.charges, [])
        self.go(end + dt.timedelta(days=3))                                        # but a shorter outage still catches up
        self.assertEqual(len(self.paystack.charges), 1)

    def test_a_card_that_is_not_saved_is_never_charged_and_gets_reminders_instead(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end + H)
        self.assertEqual(self.paystack.charges, [])
        self.assertTrue(self.mail)

    def test_one_customers_problem_does_not_stop_the_others(self):
        a = self.account('a@example.com', '08011111111')
        b = self.account('b@example.com', '08022222222')
        end = self.end(a)
        original = v2.card_token

        def picky(account):
            if account['email'] == 'a@example.com':
                raise RuntimeError('corrupt record')
            return original(account)
        with mock.patch.object(v2, 'card_token', picky):
            summary = self.go(end + H)
        self.assertGreaterEqual(summary['errors'], 1)
        self.assertEqual(len(self.paystack.charges), 1)
        self.assertEqual(self.paystack.charges[0]['email'], 'b@example.com')


class ReminderTests(Base):
    def test_a_bank_transfer_customer_gets_reminders_at_5_3_1_days_and_on_the_day_each_once_with_a_payment_link(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        for days, subject in ((5, 'in 5 days'), (3, 'in 3 days'), (1, 'in 1 day'), (0, 'today')):
            before = len(self.mail)
            self.go(end - dt.timedelta(days=days) + dt.timedelta(minutes=1))
            self.go(end - dt.timedelta(days=days) + dt.timedelta(minutes=30))          # again: nothing new
            self.assertEqual(len(self.mail), before + 1, days)
            self.assertIn(subject, self.mail[-1][1])
            self.assertIn('https://pay.example/' + acct['_id'], self.mail[-1][2])
        self.assertEqual(len([m for m in self.mail if 'ends' in m[1]]), 4)

    def test_nothing_is_sent_between_reminders(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end - dt.timedelta(days=20))
        self.go(end - dt.timedelta(days=5, hours=1))                                # one hour before the first reminder is due
        self.assertEqual(self.mail, [])

    def test_a_late_timer_sends_only_the_newest_reminder_not_a_burst(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end - dt.timedelta(hours=12))                                       # the timer was down for 4 days
        self.assertEqual(len(self.mail), 1)
        self.assertIn('in 1 day', self.mail[0][1])
        self.go(end - dt.timedelta(hours=6))
        self.assertEqual(len(self.mail), 1)                                         # the older ones were skipped, not queued

    def test_a_reminder_that_is_a_day_and_a_half_late_is_skipped_not_sent_stale(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end - dt.timedelta(days=3) + dt.timedelta(hours=31))
        self.assertEqual([m for m in self.mail if 'in 3 days' in m[1]], [])

    def test_when_the_plan_has_ended_they_are_told_once(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end + 2 * H)
        self.go(end + 5 * H)
        ended = [m for m in self.mail if 'has ended' in m[1]]
        self.assertEqual(len(ended), 1)
        self.assertIn('still free', ended[0][2])
        self.go(end + dt.timedelta(days=4))
        self.assertEqual(len([m for m in self.mail if 'has ended' in m[1]]), 1)

    def test_paying_before_the_end_cancels_the_remaining_reminders(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)
        self.go(end - dt.timedelta(days=5) + dt.timedelta(minutes=1))
        tx = FakePaystack.tx('early', 'ada@example.com', 200000, end - dt.timedelta(days=4))
        tx['channel'], tx['authorization']['reusable'] = 'bank_transfer', False
        tx['metadata'] = {'product': 'laptopseal_v2', 'account_id': acct['_id']}
        v2.record_payment(self.db, acct, tx, 'renewal', end - dt.timedelta(days=4))
        count = len(self.mail)
        self.go(end - dt.timedelta(days=1) + dt.timedelta(minutes=1))
        self.assertEqual(len(self.mail), count)

    def test_card_customers_with_auto_renew_get_no_reminders_only_receipts(self):
        acct = self.account()
        end = self.end(acct)
        self.go(end - dt.timedelta(days=5) + dt.timedelta(minutes=1))
        self.go(end - dt.timedelta(days=1) + dt.timedelta(minutes=1))
        self.assertEqual(self.mail, [])

    def test_a_card_customer_who_turned_auto_renew_off_gets_the_reminders(self):
        acct = self.account(auto_off=True)
        end = self.end(acct)
        self.go(end - dt.timedelta(days=3) + dt.timedelta(minutes=1))
        self.assertEqual(len(self.mail), 1)

    def test_if_the_payment_link_cannot_be_made_the_reminder_still_goes_out_with_in_app_instructions(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)

        def broken(account, when):
            raise RuntimeError('Paystack down')
        sched.run_renewals(self.db, self.paystack, self.send, end - dt.timedelta(days=1) + dt.timedelta(minutes=5), True, broken)
        self.assertEqual(len(self.mail), 1)
        self.assertIn('go to License', self.mail[0][2])
        self.assertNotIn('https://', self.mail[0][2])

    def test_a_failing_email_service_does_not_stop_anything(self):
        acct = self.account(channel='bank_transfer', reusable=False)
        end = self.end(acct)

        def down(*args):
            raise RuntimeError('Brevo down')
        summary = sched.run_renewals(self.db, self.paystack, down, end - dt.timedelta(days=1) + dt.timedelta(minutes=5), True, None)
        self.assertEqual(summary['errors'], 0)


class HeartbeatAndReversalTests(Base):
    def test_the_dashboard_can_tell_whether_the_outside_timer_is_alive(self):
        self.assertEqual(sched.scheduler_status(self.db, NOW), {'healthy': False, 'last_run': None, 'minutes_ago': None})
        self.go(NOW)
        self.assertTrue(sched.scheduler_status(self.db, NOW + dt.timedelta(minutes=10))['healthy'])
        late = sched.scheduler_status(self.db, NOW + dt.timedelta(minutes=16))
        self.assertEqual((late['healthy'], late['minutes_ago']), (False, 16))

    def test_a_refunded_payment_stops_counting_and_the_other_payments_are_untouched(self):
        acct = self.account()
        first_end = self.end(acct)
        later = NOW + dt.timedelta(days=10)
        tx = FakePaystack.tx('second', 'ada@example.com', 200000, later)
        tx['metadata'] = {'product': 'laptopseal_v2', 'account_id': acct['_id']}
        v2.record_payment(self.db, acct, tx, 'renewal', later)
        self.assertEqual(self.end(acct), later + dt.timedelta(days=30))
        after = v2.reverse_payment(self.db, 'second', later)
        self.assertEqual(after['access_until'], first_end)                           # back to the first payment's end
        self.assertIsNone(v2.reverse_payment(self.db, 'second', later))              # reversing twice does nothing
        self.assertIsNone(v2.reverse_payment(self.db, 'unknown', later))
        only = v2.reverse_payment(self.db, 'first-' + acct['_id'], later)
        self.assertIsNone(only['access_until'])                                      # nothing left: no access
        self.assertIsNone(v2.licence_end(only))

    def test_card_token_is_only_available_for_a_real_saved_card(self):
        acct = self.account()
        self.assertEqual(v2.card_token(acct), 'AUTH_abc123')
        self.assertIsNone(v2.card_token(dict(acct, card=None)))
        self.assertIsNone(v2.card_token(dict(acct, card={'reusable': False, 'token': 'x'})))
        self.assertIsNone(v2.card_token(dict(acct, card={'reusable': True, 'token': 'not-a-valid-token'})))
        with mock.patch.dict(os.environ, {'LAPTOPSEAL_V2_CARD_KEY': ''}):
            self.assertIsNone(v2.card_token(acct))


if __name__ == '__main__':
    unittest.main()
