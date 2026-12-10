"""LaptopSeal 2.0 admin dashboard and public page (Phase 4)."""
import datetime as dt
import importlib
import json
import os
import sys
import unittest
from unittest.mock import patch

import mongomock
from cryptography.fernet import Fernet
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', 'test-pepper-for-unit-tests-only')
import laptopseal_v2 as v2  # noqa: E402
import laptopseal_v2_admin as admin  # noqa: E402
import laptopseal_v2_scheduler as sched  # noqa: E402

v2.PIN_ITERATIONS = 1000
NOW = dt.datetime(2026, 12, 9, 12, 0, 0)
HW = {'system_uuid': 'AAAA-1111-UUID', 'board_serial': 'BOARD-SERIAL-9', 'disk_serial': 'DISK-SERIAL-77', 'cpu_id': 'BFEBFBFF000906EA'}


def make_account(db, email='ada@example.com', phone='08031234567', name='Ada Obi', paid_at=NOW, channel='card', reference=None):
    account = v2.create_pending_account(db, name, email, phone, '48213', paid_at)
    tx = {'status': 'success', 'reference': reference or 'ref-' + account['_id'], 'amount': v2.PRICE_KOBO, 'currency': 'NGN', 'channel': channel,
          'paid_at': paid_at.isoformat() + 'Z', 'metadata': {'product': 'laptopseal_v2', 'account_id': account['_id']}, 'customer': {'email': email},
          'authorization': {'authorization_code': 'AUTH_secret123', 'reusable': channel == 'card', 'last4': '4081', 'brand': 'visa'}}
    v2.record_payment(db, account, tx, 'signup', paid_at)
    return db.lv2_accounts.find_one({'_id': account['_id']})


class Base(unittest.TestCase):
    def setUp(self):
        freeze = patch('mongomock.utcnow', return_value=NOW)
        freeze.start()
        self.addCleanup(freeze.stop)
        env = patch.dict(os.environ, {'LAPTOPSEAL_V2_CARD_KEY': Fernet.generate_key().decode()})
        env.start()
        self.addCleanup(env.stop)
        self.db = mongomock.MongoClient()['admin_test']
        v2.ensure_indexes(self.db)


class OverviewTests(Base):
    def test_an_empty_system_shows_zeros_and_an_unhealthy_timer(self):
        data = admin.overview(self.db, NOW)
        self.assertEqual((data['stats']['accounts'], data['stats']['revenue']['all'], data['accounts']), (0, 0, []))
        self.assertFalse(data['timer']['healthy'])
        self.assertEqual(len(data['revenue_by_day']), 30)

    def test_plans_are_counted_as_running_ended_or_not_paid(self):
        make_account(self.db, 'run@example.com', '08011111111')
        old = make_account(self.db, 'old@example.com', '08022222222', paid_at=NOW - dt.timedelta(days=40))
        v2.create_pending_account(self.db, 'Pending Person', 'pend@example.com', '08033333333', '48213', NOW)
        s = admin.overview(self.db, NOW)['stats']
        self.assertEqual((s['accounts'], s['active'], s['plans_running'], s['plans_ended'], s['pending']), (3, 2, 1, 1, 1))

    def test_revenue_counts_paid_money_by_lagos_day_and_ignores_reversed_payments(self):
        make_account(self.db, 'a@example.com', '08011111111', paid_at=dt.datetime(2026, 12, 9, 11, 0))
        make_account(self.db, 'b@example.com', '08022222222', paid_at=dt.datetime(2026, 12, 8, 23, 30))     # 00:30 on the 9th in Lagos
        make_account(self.db, 'c@example.com', '08033333333', paid_at=dt.datetime(2026, 12, 1, 9, 0))
        make_account(self.db, 'd@example.com', '08044444444', paid_at=dt.datetime(2026, 11, 1, 9, 0), reference='old-one')
        refunded = make_account(self.db, 'e@example.com', '08055555555', paid_at=dt.datetime(2026, 12, 9, 10, 0), reference='refunded')
        v2.reverse_payment(self.db, 'refunded', NOW)
        data = admin.overview(self.db, NOW)
        self.assertEqual(data['stats']['revenue'], {'today': 4000, 'week': 4000, 'month': 6000, 'all': 8000})
        today = [x for x in data['revenue_by_day'] if x['day'] == '2026-12-09'][0]
        self.assertEqual((today['payments'], today['naira']), (2, 4000))
        self.assertEqual(len(data['revenue_by_day']), 30)
        self.assertEqual([p['status'] for p in data['recent_payments'] if p['reference'] == 'refunded'], ['reversed'])

    def test_plans_ending_soon_say_what_will_happen_to_each(self):
        make_account(self.db, 'card@example.com', '08011111111', paid_at=NOW - dt.timedelta(days=25))
        make_account(self.db, 'bank@example.com', '08022222222', paid_at=NOW - dt.timedelta(days=27), channel='bank_transfer')
        make_account(self.db, 'later@example.com', '08033333333', paid_at=NOW - dt.timedelta(days=5))
        rows = admin.overview(self.db, NOW)['expiring']
        self.assertEqual([r['email'] for r in rows], ['bank@example.com', 'card@example.com'])               # soonest first
        self.assertEqual([r['auto_renew'] for r in rows], [False, True])

    def test_trouble_with_renewals_and_flagged_accounts_are_listed_together(self):
        a = make_account(self.db, 'retry@example.com', '08011111111')
        b = make_account(self.db, 'failed@example.com', '08022222222')
        c = make_account(self.db, 'fine@example.com', '08033333333')
        d = make_account(self.db, 'busy@example.com', '08044444444')
        self.db.lv2_renewals.insert_one({'_id': 'x1', 'account_id': a['_id'], 'cycle_end': NOW, 'state': 'retrying', 'next_at': NOW, 'attempts': [{'n': 1}]})
        self.db.lv2_accounts.update_one({'_id': b['_id']}, {'$set': {'renewal_failed_at': NOW}})
        for number in range(11):
            v2.activate_laptop(self.db, d, {'system_uuid': 'U-%04d' % number, 'board_serial': 'B-%04d' % number, 'disk_serial': 'D-%04d' % number, 'cpu_id': 'C-%04d' % number}, NOW)
        data = admin.overview(self.db, NOW)
        self.assertEqual(sorted(r['email'] for r in data['attention']), ['busy@example.com', 'failed@example.com', 'retry@example.com'])
        self.assertEqual((data['stats']['renewal_attention'], data['stats']['flagged']), (2, 1))
        retry = [r for r in data['attention'] if r['email'] == 'retry@example.com'][0]
        self.assertEqual((retry['renewal']['state'], retry['renewal']['tries']), ('retrying', 1))

    def test_search_and_plan_filter(self):
        make_account(self.db, 'ada@example.com', '08031234567', name='Ada Obi')
        make_account(self.db, 'bola@example.com', '08099999999', name='Bola Ade')
        self.assertEqual([r['email'] for r in admin.overview(self.db, NOW, 'ADA')['accounts']].count('ada@example.com'), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, 'bola')['accounts']), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, '0803 123')['accounts']), 1)                       # how people type a number
        self.assertEqual(len(admin.overview(self.db, NOW, '08099')['accounts']), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, '+234 803 123')['accounts']), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, '0803')['accounts']), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, '0809')['accounts']), 1)
        self.assertEqual(len(admin.overview(self.db, NOW, '08')['accounts']), 0)                              # too short to mean anything
        self.assertEqual(len(admin.overview(self.db, NOW, '', 'running')['accounts']), 2)
        self.assertEqual(len(admin.overview(self.db, NOW, '', 'ended')['accounts']), 0)
        self.assertEqual(admin.overview(self.db, NOW, 'bola')['stats']['accounts'], 2)                        # totals ignore the search

    def test_laptop_places_are_counted_for_life_and_usage_is_summarised(self):
        acct = make_account(self.db)
        l1, _ = v2.activate_laptop(self.db, acct, HW, NOW)
        l2, _ = v2.activate_laptop(self.db, acct, dict(HW, system_uuid='ZZZZ-2222', board_serial='B2-2222', disk_serial='D2-2222', cpu_id='C2-2222'), NOW)
        v2.remove_laptop(self.db, acct['_id'], l2['_id'], NOW)
        v2.accept_usage(self.db, l1, [{'id': 'e1', 'check': 'temperature', 'at': '2026-12-08T10:00:00Z'}, {'id': 'e2', 'check': 'temperature', 'at': '2026-12-08T11:00:00Z'},
                                      {'id': 'e3', 'check': 'ssd', 'at': '2026-12-08T12:00:00Z'}, {'id': 'e4', 'check': 'old', 'at': '2026-10-01T12:00:00Z'}], NOW)
        data = admin.overview(self.db, NOW)
        self.assertEqual((data['stats']['laptops_used'], data['stats']['laptops_active'], data['stats']['usage_events_7d']), (2, 1, 3))
        self.assertEqual(data['usage_by_check'], [{'check': 'temperature', 'events': 2}, {'check': 'ssd', 'events': 1}])

    def test_a_payment_that_lost_its_account_is_counted_so_it_cannot_be_missed(self):
        self.assertEqual(admin.overview(self.db, NOW)['stats']['orphan_payments'], 0)
        self.db.lv2_audit.insert_one({'at': NOW, 'account_id': 'acct_gone', 'event': 'orphan_payment', 'reference': 'lv2-x'})
        self.assertEqual(admin.overview(self.db, NOW)['stats']['orphan_payments'], 1)

    def test_the_timer_light_reflects_the_last_run(self):
        sched.run_renewals(self.db, object(), lambda *a: True, NOW)
        self.assertTrue(admin.overview(self.db, NOW + dt.timedelta(minutes=5))['timer']['healthy'])
        self.assertFalse(admin.overview(self.db, NOW + dt.timedelta(minutes=30))['timer']['healthy'])


class DetailAndExportTests(Base):
    def test_the_detail_view_shows_everything_and_none_of_the_secrets(self):
        acct = make_account(self.db)
        laptop, _ = v2.activate_laptop(self.db, acct, HW, NOW, label='Shop laptop 1')
        v2.accept_usage(self.db, laptop, [{'id': 'e1', 'check': 'battery', 'at': '2026-12-09T09:00:00Z'}], NOW)
        later = NOW + dt.timedelta(days=3)
        tx = {'status': 'success', 'reference': 'second', 'amount': 200000, 'currency': 'NGN', 'channel': 'bank_transfer', 'paid_at': later.isoformat() + 'Z',
              'metadata': {'product': 'laptopseal_v2', 'account_id': acct['_id']}, 'customer': {'email': acct['email']}}
        v2.record_payment(self.db, acct, tx, 'renewal', later)
        v2.reverse_payment(self.db, 'second', later, 'refunded by request')
        detail = admin.account_detail(self.db, acct['_id'], later)
        self.assertEqual([p['status'] for p in detail['payments']], ['reversed', 'paid'])
        self.assertEqual(detail['payments'][0]['reversal_reason'], 'refunded by request')
        self.assertEqual((detail['laptops'][0]['label'], detail['laptops'][0]['usage_events'], detail['laptops'][0]['last_check']), ('Shop laptop 1', 1, 'battery'))
        self.assertTrue(any(a['event'] == 'payment_reversed' for a in detail['audit']))
        text = json.dumps(detail)
        for secret in ('pin_hash', 'pbkdf2', 'AUTH_secret123', 'token', 'poll_hash', 'components'):
            self.assertNotIn(secret, text)
        self.assertIsNone(admin.account_detail(self.db, 'acct_nope', NOW))

    def test_the_payments_csv_is_complete_and_safe_to_open_in_a_spreadsheet(self):
        make_account(self.db, 'ada@example.com', '08031234567', name='=HYPERLINK("http://evil.example","click")')
        make_account(self.db, 'bola@example.com', '08099999999', name='+Bola', reference='r2')
        v2.reverse_payment(self.db, 'r2', NOW)
        rows = admin.payments_csv(self.db).strip().splitlines()
        self.assertEqual(rows[0], 'paid_at_utc,reference,account_name,account_email,amount_naira,channel,source,status,period_end_utc')
        self.assertEqual(len(rows), 3)
        self.assertIn("'=HYPERLINK", rows[1] if 'HYPERLINK' in rows[1] else rows[2])
        self.assertTrue(all(not cell.startswith(('=', '+', '@')) for row in rows[1:] for cell in row.split(',')))
        self.assertIn('reversed', '\n'.join(rows))
        self.assertIn('2000', rows[1])

    def test_reversing_a_payment_needs_a_reason_and_recalculates_access(self):
        acct = make_account(self.db, reference='only-payment')
        with self.assertRaises(v2.V2Error):
            admin.reverse_payment_action(self.db, 'only-payment', '', NOW)
        with self.assertRaises(v2.V2Error) as unknown:
            admin.reverse_payment_action(self.db, 'nope', 'refund', NOW)
        self.assertEqual(unknown.exception.status, 404)
        after = admin.reverse_payment_action(self.db, 'only-payment', '  refunded   in Paystack ', NOW)
        self.assertIsNone(after['access_until'])
        self.assertEqual(self.db.lv2_payments.find_one({})['reversal_reason'], 'refunded in Paystack')
        with self.assertRaises(v2.V2Error):
            admin.reverse_payment_action(self.db, 'only-payment', 'again', NOW)                    # already reversed

    def test_a_reversed_payment_shows_its_places_and_laptops_and_can_be_restored(self):
        acct = make_account(self.db, reference='first-pay')
        locked_laptop, _ = v2.activate_laptop(self.db, acct, HW, NOW)
        later = NOW + dt.timedelta(days=3)
        second = {'status': 'success', 'reference': 'second-pay', 'amount': v2.PRICE_KOBO, 'currency': 'NGN', 'channel': 'bank_transfer',
                  'paid_at': later.isoformat() + 'Z', 'metadata': {'product': 'laptopseal_v2', 'account_id': acct['_id']},
                  'customer': {'email': 'ada@example.com'}}
        v2.record_payment(self.db, acct, second, 'renewal', later)
        admin.reverse_payment_action(self.db, 'first-pay', 'chargeback', later)
        detail = admin.account_detail(self.db, acct['_id'], later)
        by_ref = {p['reference']: p for p in detail['payments']}
        self.assertEqual((by_ref['first-pay']['status'], by_ref['first-pay']['laptops_tied'], by_ref['first-pay']['places_used']), ('reversed', 1, 1))
        self.assertEqual((by_ref['second-pay']['open'], by_ref['second-pay']['places']), (True, 50))
        self.assertEqual((detail['laptops'][0]['locked'], detail['laptops'][0]['payment']), (True, 'first-pay'))
        self.assertEqual(detail['account']['places_left'], 50)                                  # the reversed payment's unused places are closed
        self.assertIn('1 laptops locked (payment reversed)', detail['account']['flags'])
        self.assertIn(acct['email'], [a['email'] for a in admin.overview(self.db, later)['attention']])
        admin.restore_payment_action(self.db, 'first-pay', later)
        detail = admin.account_detail(self.db, acct['_id'], later)
        self.assertFalse(detail['laptops'][0]['locked'])
        self.assertEqual(detail['account']['places_left'], 99)
        with self.assertRaises(v2.V2Error) as caught:
            admin.restore_payment_action(self.db, 'first-pay', later)                            # not reversed any more
        self.assertEqual(caught.exception.status, 404)

    def test_one_locked_laptop_can_be_unlocked_on_its_own(self):
        acct = make_account(self.db, reference='only-pay')
        first, _ = v2.activate_laptop(self.db, acct, HW, NOW)
        other, _ = v2.activate_laptop(self.db, acct, dict(HW, system_uuid='ZZZZ-2', board_serial='B2-2', disk_serial='D2-2', cpu_id='C2-2'), NOW)
        v2.reverse_payment(self.db, 'only-pay', NOW)
        admin.unlock_laptop_action(self.db, first['_id'], NOW)
        locked = {d['_id']: bool(d.get('locked_at')) for d in self.db.lv2_laptops.find({})}
        self.assertEqual(locked, {first['_id']: False, other['_id']: True})
        with self.assertRaises(v2.V2Error) as caught:
            admin.unlock_laptop_action(self.db, first['_id'], NOW)
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(v2.V2Error):
            admin.unlock_laptop_action(self.db, 'lap_nope', NOW)

    def test_clearing_a_lock_lets_the_customer_try_again(self):
        acct = make_account(self.db)
        for _ in range(5):
            with self.assertRaises(v2.V2Error):
                v2.sign_in(self.db, 'ada@example.com', '11222', HW, object(), NOW)
        self.assertEqual(v2.lock_state(self.db, 'ada@example.com', NOW)[0], 'locked')
        admin.clear_lock_action(self.db, acct['_id'], NOW)
        self.assertEqual(v2.lock_state(self.db, 'ada@example.com', NOW)[0], 'open')
        self.assertEqual(v2.lock_state(self.db, '08031234567', NOW)[0], 'open')
        self.assertTrue(self.db.lv2_audit.find_one({'event': 'admin_cleared_lock'}))
        with self.assertRaises(v2.V2Error):
            admin.clear_lock_action(self.db, 'acct_nope', NOW)


class RealSiteTests(unittest.TestCase):
    """The same screens through the REAL website: sign-in, CSRF, password re-entry and the old sales pages."""

    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only', 'FLASK_SECRET_KEY': 'synthetic-admin-secret',
                                          'LAPTOPSEAL_V2_CARD_KEY': Fernet.generate_key().decode()})
        cls.env.start()
        cls.imported_here = 'app' not in sys.modules
        with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
            cls.backend = importlib.import_module('app')
        cls.backend.app.config['TESTING'] = True
        cls.mongo_patch = patch.object(cls.backend, '_mongo_client', mongomock.MongoClient())
        cls.mongo_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.mongo_patch.stop()
        cls.env.stop()
        if cls.imported_here:
            sys.modules.pop('app', None)

    def setUp(self):
        self.client = self.backend.app.test_client()
        self.db = self.backend.get_db()
        for name in self.db.list_collection_names():
            self.db[name].delete_many({})
        self.password = 'right-admin-password'
        for target, value in (('ADMIN_PASSWORD_HASH', generate_password_hash(self.password)), ('login_rate_limiter', self.backend.LoginRateLimiter())):
            patcher = patch.object(self.backend, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def sign_in(self):
        with self.client.session_transaction() as session:
            session['admin_logged_in'] = True
            session['csrf_token'] = 'known-token'

    def post(self, path, payload, token='known-token'):
        headers = {'X-CSRF-Token': token} if token else {}
        return self.client.post(path, json=payload, headers=headers)

    def paid(self, **kw):
        # created "now" so the dashboard (which uses the real clock) sees a running plan
        return make_account(self.db, paid_at=dt.datetime.utcnow().replace(microsecond=0), **kw)

    def test_everything_needs_the_administrator_to_be_signed_in(self):
        self.assertEqual(self.client.get('/victor-admin/laptopseal-v2').status_code, 302)
        for path in ('/victor-admin/laptopseal-v2/data', '/victor-admin/laptopseal-v2/account/x', '/victor-admin/laptopseal-v2/payments.csv'):
            self.assertEqual(self.client.get(path).status_code, 401, path)
        for path in ('/victor-admin/laptopseal-v2/reverse-payment', '/victor-admin/laptopseal-v2/clear-lock',
                     '/victor-admin/laptopseal-v2/restore-payment', '/victor-admin/laptopseal-v2/unlock-laptop'):
            self.assertEqual(self.client.post(path, json={}).status_code, 401, path)

    def test_signed_in_the_page_the_numbers_and_the_export_work(self):
        self.paid()
        self.sign_in()
        page = self.client.get('/victor-admin/laptopseal-v2')
        self.assertEqual(page.status_code, 200)
        self.assertIn('LAPTOPSEAL 2.0', page.get_data(as_text=True))
        self.assertEqual(page.headers['Cache-Control'], 'no-store, max-age=0')
        data = self.client.get('/victor-admin/laptopseal-v2/data').get_json()
        self.assertEqual((data['stats']['accounts'], data['stats']['plans_running'], data['charging_on']), (1, 1, False))
        with patch.dict(os.environ, {'LAPTOPSEAL_V2_CHARGING': '1'}):
            self.assertTrue(self.client.get('/victor-admin/laptopseal-v2/data').get_json()['charging_on'])
        account_id = data['accounts'][0]['id']
        self.assertEqual(self.client.get('/victor-admin/laptopseal-v2/account/' + account_id).status_code, 200)
        self.assertEqual(self.client.get('/victor-admin/laptopseal-v2/account/acct_nope').status_code, 404)
        csv_response = self.client.get('/victor-admin/laptopseal-v2/payments.csv')
        self.assertEqual((csv_response.status_code, csv_response.mimetype), (200, 'text/csv'))
        self.assertIn('attachment', csv_response.headers['Content-Disposition'])

    def test_the_two_actions_are_protected_by_name_and_need_the_csrf_token_and_the_password(self):
        self.assertIn('v2_admin_reverse_payment', self.backend.ADMIN_WRITE_ENDPOINTS)
        self.assertIn('v2_admin_clear_lock', self.backend.ADMIN_WRITE_ENDPOINTS)
        self.assertIn('v2_admin_restore_payment', self.backend.ADMIN_WRITE_ENDPOINTS)
        self.assertIn('v2_admin_unlock_laptop', self.backend.ADMIN_WRITE_ENDPOINTS)
        account = self.paid()
        self.sign_in()
        payment = self.db.lv2_payments.find_one({})
        body = {'reference': payment['reference'], 'reason': 'refunded', 'password': self.password}
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/reverse-payment', body, token=None).status_code, 400)       # no token
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/reverse-payment', body, token='wrong').status_code, 400)
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'paid')
        wrong = self.post('/victor-admin/laptopseal-v2/reverse-payment', dict(body, password='nope'))
        self.assertEqual(wrong.status_code, 403)
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'paid')
        right = self.post('/victor-admin/laptopseal-v2/reverse-payment', body)
        self.assertEqual((right.status_code, right.get_json()['success']), (200, True))
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'reversed')
        self.assertIsNone(self.db.lv2_accounts.find_one({'_id': account['_id']})['access_until'])
        # and the way back needs the same protections
        undo = {'reference': payment['reference'], 'password': self.password}
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/restore-payment', undo, token=None).status_code, 400)
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/restore-payment', dict(undo, password='nope')).status_code, 403)
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'reversed')
        back = self.post('/victor-admin/laptopseal-v2/restore-payment', undo)
        self.assertEqual((back.status_code, back.get_json()['success']), (200, True))
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'paid')
        right_now = dt.datetime.utcnow().replace(microsecond=0)
        laptop, _ = v2.activate_laptop(self.db, self.db.lv2_accounts.find_one({'_id': account['_id']}), HW, right_now)
        v2.reverse_payment(self.db, payment['reference'], right_now)
        no_token = self.post('/victor-admin/laptopseal-v2/unlock-laptop', {'laptop_id': laptop['_id'], 'password': self.password}, token=None)
        self.assertEqual(no_token.status_code, 400)
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/unlock-laptop', {'laptop_id': laptop['_id'], 'password': 'nope'}).status_code, 403)
        self.assertTrue(self.db.lv2_laptops.find_one({'_id': laptop['_id']}).get('locked_at'))
        done = self.post('/victor-admin/laptopseal-v2/unlock-laptop', {'laptop_id': laptop['_id'], 'password': self.password})
        self.assertEqual((done.status_code, done.get_json()['success']), (200, True))
        self.assertFalse(self.db.lv2_laptops.find_one({'_id': laptop['_id']}).get('locked_at'))

    def test_guessing_the_administrator_password_through_these_actions_gets_locked_out_like_signing_in(self):
        self.paid()
        self.sign_in()
        reference = self.db.lv2_payments.find_one({})['reference']
        for _ in range(5):
            self.assertEqual(self.post('/victor-admin/laptopseal-v2/reverse-payment', {'reference': reference, 'reason': 'x y z', 'password': 'guess'}).status_code, 403)
        locked = self.post('/victor-admin/laptopseal-v2/reverse-payment', {'reference': reference, 'reason': 'x y z', 'password': self.password})
        self.assertEqual(locked.status_code, 403)                                           # even the RIGHT password is refused while locked
        self.assertEqual(self.db.lv2_payments.find_one({})['status'], 'paid')

    def test_clear_lock_through_the_site(self):
        account = self.paid()
        self.sign_in()
        os.environ.setdefault('LAPTOPSEAL_V2_PEPPER', 'test-pepper-for-unit-tests-only')
        for _ in range(5):
            v2.record_failure(self.db, account['email'], dt.datetime.utcnow())
        self.assertEqual(v2.lock_state(self.db, account['email'], dt.datetime.utcnow())[0], 'locked')
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/clear-lock', {'account_id': account['_id'], 'password': 'nope'}).status_code, 403)
        self.assertEqual(self.post('/victor-admin/laptopseal-v2/clear-lock', {'account_id': account['_id'], 'password': self.password}).status_code, 200)
        self.assertEqual(v2.lock_state(self.db, account['email'], dt.datetime.utcnow())[0], 'open')

    def test_the_admin_page_script_is_valid_javascript(self):
        import re
        import subprocess
        import tempfile
        self.sign_in()
        html = self.client.get('/victor-admin/laptopseal-v2').get_data(as_text=True)
        script = re.search(r'<script>(.*)</script>', html, re.S).group(1)
        path = os.path.join(tempfile.gettempdir(), 'v2_admin_script_check.js')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(script)
        try:
            result = subprocess.run(['node', '--check', path], capture_output=True, text=True)
        except FileNotFoundError:
            self.skipTest('node is not installed')
        self.assertEqual(result.returncode, 0, result.stderr)

    # ---------------------------------------------------------------- the public page and the old sales
    def test_the_public_page_is_the_old_one_until_2_0_is_switched_on(self):
        html = self.client.get('/laptopseal').get_data(as_text=True)
        self.assertIn('CHOOSE YOUR PLAN', html)
        self.assertNotIn('activate inside the app', html)

    def test_when_2_0_is_on_the_public_page_is_the_simple_one_with_one_price_and_a_download_button(self):
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2'}):
            response = self.client.get('/laptopseal')
            html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('&#8358;2,000', html)
        self.assertIn('activate inside the app', html)
        self.assertIn('/laptopseal/download', html)
        self.assertIn('data-track-event="download_click"', html)
        self.assertIn('/static/js/site-activity.js', html)
        for gone in ('CHOOSE YOUR PLAN', '8,000', '30,000', '60,000', 'Resend my access', 'activation key', 'ACTIVATE BY PHONE QR', 'plan_click', 'vendor/purchase'):
            self.assertNotIn(gone, html, gone)
        for image in ('/static/images/laptopseal/plan-screen.png', '/static/images/laptopseal/app-store.png'):
            self.assertIn(image, html)
            self.assertEqual(self.client.get(image).status_code, 200, image)

    def test_the_new_page_is_honest_about_the_laptop_limit(self):
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2'}):
            html = self.client.get('/laptopseal').get_data(as_text=True)
        for present in ('50 places for new laptops', 'never takes a place again', 'never need a second account',
                        'Unused places end when the 30 days', 'What if a payment is refunded?', 'they work again'):
            self.assertIn(present, html, present)
        for gone in ('for good', 'create another account', 'Up to 50 laptops'):
            self.assertNotIn(gone, html, gone)

    def test_when_2_0_is_on_the_old_package_purchase_is_closed_but_everything_else_is_left_alone(self):
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2'}):
            for path in ('/laptopseal/vendor/initialize_payment', '/laptopseal/initialize_payment'):
                reply = self.client.post(path, json={'email': 'a@b.com', 'plan_id': 'single'})
                self.assertEqual(reply.status_code, 410, path)
                self.assertIn('inside the app', reply.get_json()['error'])
            self.assertEqual(self.client.get('/laptopseal/vendor/purchase').headers['Location'], '/laptopseal')
            self.assertEqual(self.client.get('/laptopseal/download').status_code, 302)                      # still sends people to the download
            self.assertEqual(self.client.get('/laptopseal/version.json').status_code, 200)                  # the updater still works
            self.assertNotEqual(self.client.post('/laptopseal/verify_payment', json={}).status_code, 410)   # in-flight payments can finish

    def test_while_2_0_is_off_the_old_purchase_routes_are_not_closed(self):
        reply = self.client.post('/laptopseal/vendor/initialize_payment', json={'email': 'a@b.com', 'plan_id': 'single'})
        self.assertNotEqual(reply.status_code, 410)
        self.assertNotEqual(self.client.get('/laptopseal/vendor/purchase').status_code, 302)

    def test_the_old_terms_show_until_2_0_is_on_and_the_new_terms_after(self):
        old = self.client.get('/terms').get_data(as_text=True)
        self.assertIn('Reseller', old)
        self.assertNotIn('5-Digit Code', old)
        with patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2'}):
            new = self.client.get('/terms').get_data(as_text=True)
        self.assertEqual(self.client.get('/terms').status_code, 200)
        for present in ('₦2,000 for 30 days', 'Your Account and Your 5-Digit Code', '50 places for new laptops', 'never takes a place',
                        'Unused places do not carry over', 'your bank reverses it', 'never need a second account',
                        'Your Information and Usage Data', 'turn automatic renewal off', 'quiet check-in', 'computer’s name',
                        'We do not sell your information', 'ask us to correct or delete'):
            self.assertIn(present, new, present)
        for gone in ('Reseller', 'Single', 'license key', '8,000', '30,000', '60,000', 'DRAFT', 'Fair Use', 'suspend', 'change the price',
                     'lifetime limit', 'for good', 'create another account', 'Paying twice does not', 'Limit of 50',
                     'AI service', 'do not share', 'draftbar'):
            self.assertNotIn(gone, new, gone)
        self.assertIn('/static/js/site-activity.js', new)

    def test_the_old_admin_page_links_to_the_new_dashboard(self):
        self.sign_in()
        self.assertIn('/victor-admin/laptopseal-v2', self.client.get('/victor-admin/laptopseal').get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
