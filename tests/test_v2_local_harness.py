"""The Phase 1 test page: loads, drives the real v2 API, supports pretend time, and refuses live keys."""
import datetime as dt
import os
import re
import subprocess
import tempfile
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))
import v2_local_harness as harness  # noqa: E402
import laptopseal_v2 as v2  # noqa: E402
from tests.test_laptopseal_v2_api import FakePaystack  # noqa: E402

v2.PIN_ITERATIONS = 1000


class HarnessTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'LAPTOPSEAL_LICENSING_MODE': 'v2'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.paystack = FakePaystack()
        self.app = harness.build_app(self.paystack, {'days': 0.0})
        self.client = self.app.test_client()

    def post(self, path, payload):
        response = self.client.post(path, json=payload)
        return response.status_code, response.get_json()

    def pay(self, reference, channel='card'):
        now = dt.datetime.utcnow()
        self.paystack.succeed(reference, channel=channel, reusable=channel == 'card', paid_at=now)

    def test_page_loads_and_lists_the_pretend_laptops(self):
        page = self.client.get('/').get_data(as_text=True)
        self.assertIn('LaptopSeal 2.0', page)
        for name in harness.LAPTOPS:
            self.assertIn('value="%s"' % name, page)

    def test_the_two_laptop_test_controls_show_blocks_reverse_restore_and_fill_places(self):
        laptop_a = self.client.get('/harness/laptop/A').get_json()
        _s, started = self.post('/api/v2/signup/start', {'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                         'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'})
        self.pay(started['reference'])
        self.post('/api/v2/payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'],
                                             'components': laptop_a, 'label': 'Laptop A'})
        view = self.client.get('/harness/blocks').get_json()
        self.assertEqual((view['payments'][0]['places'], view['payments'][0]['places_used']), (50, 1))
        self.assertEqual((view['laptops'][0]['block'], view['laptops'][0]['locked']), (started['reference'], False))
        self.assertTrue(self.post('/harness/reverse', {'reference': started['reference']})[1]['success'])
        view = self.client.get('/harness/blocks').get_json()
        self.assertEqual((view['payments'][0]['status'], view['laptops'][0]['locked']), ('reversed', True))
        self.assertFalse(self.post('/harness/reverse', {'reference': started['reference']})[1]['success'])      # already reversed
        self.assertTrue(self.post('/harness/restore', {'reference': started['reference']})[1]['success'])
        self.assertFalse(self.client.get('/harness/blocks').get_json()['laptops'][0]['locked'])
        self.post('/harness/set-places-used', {'used': 50})
        self.assertEqual(self.client.get('/harness/blocks').get_json()['payments'][0]['places_used'], 50)

    def test_the_pages_script_is_valid_javascript(self):
        page = self.client.get('/').get_data(as_text=True)
        script = re.search(r'<script>(.*)</script>', page, re.S).group(1)
        path = os.path.join(os.environ.get('TEMP', '.'), 'v2_harness_script_check.js')
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(script)
        try:
            result = subprocess.run(['node', '--check', path], capture_output=True, text=True)
        except FileNotFoundError:
            self.skipTest('node is not installed')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_signup_pay_signin_account_and_time_travel_through_the_page(self):
        laptop_a = self.client.get('/harness/laptop/A').get_json()
        _s, started = self.post('/api/v2/signup/start', {'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                         'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'})
        self.pay(started['reference'])
        _s, done = self.post('/api/v2/payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'],
                                                        'components': laptop_a, 'label': 'Laptop A'})
        self.assertEqual(done['state'], 'paid')
        state = self.client.get('/harness/state').get_json()
        self.assertEqual(state['accounts'][0]['status'], 'active')
        self.assertEqual(len(state['payments']), 1)
        self.assertTrue(any('New laptop' in m['subject'] for m in state['mail']))
        works = self.post('/harness/check-licence', {'licence': done['licence'], 'laptop_id': done['laptop_id']})[1]
        self.assertTrue(works['works'])
        # pretend 31 days pass: card accounts still have the 24 hour margin until day 31, so use 32 days
        self.post('/harness/time', {'days': 32})
        self.assertFalse(self.post('/harness/check-licence', {'licence': done['licence'], 'laptop_id': done['laptop_id']})[1]['works'])
        status, answer = self.post('/api/v2/signin', {'identifier': 't@example.com', 'pin': '48213', 'components': laptop_a})
        self.assertEqual((status, answer['code']), (402, 'expired'))
        # renewing while time-travelled starts the new 30 days at the pretend "now", not at the real time
        _s, renew = self.post('/api/v2/pay/renew', {'identifier': 't@example.com', 'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'transfer'})
        self.pay(renew['reference'], 'transfer')
        _s, fresh = self.post('/api/v2/payment/status', {'reference': renew['reference'], 'poll_secret': renew['poll_secret'], 'components': laptop_a})
        self.assertEqual(fresh['state'], 'paid')
        self.assertTrue(self.post('/harness/check-licence', {'licence': fresh['licence'], 'laptop_id': fresh['laptop_id']})[1]['works'])
        ahead = self.client.get('/harness/state').get_json()
        self.assertEqual(ahead['days_ahead'], 32)
        self.assertEqual(len(ahead['payments']), 2)

    def test_swapped_ssd_is_the_same_laptop_and_a_cheap_laptop_with_junk_serials_still_works(self):
        a = self.client.get('/harness/laptop/A').get_json()
        swapped = self.client.get('/harness/laptop/A-newssd').get_json()
        cheap = self.client.get('/harness/laptop/cheap').get_json()
        _s, started = self.post('/api/v2/signup/start', {'name': 'Test', 'email': 't@example.com', 'phone': '08031234567', 'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'})
        self.pay(started['reference'])
        first = self.post('/api/v2/payment/status', {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': a})[1]
        again = self.post('/api/v2/signin', {'identifier': 't@example.com', 'pin': '48213', 'components': swapped})[1]
        self.assertEqual(first['laptop_id'], again['laptop_id'])
        junk = self.post('/api/v2/signin', {'identifier': 't@example.com', 'pin': '48213', 'components': cheap})[1]
        self.assertTrue(junk['success'])
        self.assertNotEqual(junk['laptop_id'], first['laptop_id'])

    def test_the_troubleshooting_panel_shows_what_paystack_was_asked_and_what_it_answered_with_no_secrets(self):
        _s, started = self.post('/api/v2/signup/start', {'name': 'Tee Customer', 'email': 't@example.com', 'phone': '08031234567', 'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'})
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': self.client.get('/harness/laptop/A').get_json()}
        self.post('/api/v2/payment/status', poll)
        self.post('/api/v2/payment/status', poll)                      # same answer twice: shown once
        self.pay(started['reference'])
        self.post('/api/v2/payment/status', poll)
        # a renewal link made while pretending to be 31 days ahead sends Paystack exactly the same request
        self.post('/harness/time', {'days': 31})
        _s, renew = self.post('/api/v2/pay/renew', {'identifier': 't@example.com', 'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'})
        trace = self.client.get('/harness/state').get_json()['paystack_trace']
        texts = [t['what'] for t in trace]
        self.assertEqual(len([t for t in texts if t.startswith('Payment link created')]), 2)
        self.assertTrue(any('status=success' in t for t in texts))
        self.assertEqual(len([t for t in texts if 'status=abandoned' in t]), 1)
        links = [t for t in texts if t.startswith('Payment link created')]
        self.assertIn('N2000, only card, pretend days ahead: 0.0', links[0])
        self.assertIn('N2000, only card, pretend days ahead: 31.0', links[1])
        self.assertNotIn('sk_', str(trace))
        self.assertNotIn('AUTH_', str(trace))

    def test_the_public_signing_key_is_written_for_the_desktop_apps_test_mode(self):
        from cryptography.hazmat.primitives import serialization
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'pub.pem')
            harness.build_app(self.paystack, {'days': 0.0}, public_key_file=path)
            public = serialization.load_pem_public_key(open(path, 'rb').read())
            self.assertEqual(public.__class__.__name__, 'Ed25519PublicKey')
            self.assertNotIn(b'PRIVATE', open(path, 'rb').read())

    def test_practice_mode_needs_no_key_and_a_real_looking_payment_works_end_to_end(self):
        practice = harness.PracticePaystack(5050)
        app = harness.build_app(practice, {'days': 0.0})
        client = app.test_client()
        laptop = client.get('/harness/laptop/A').get_json()
        started = client.post('/api/v2/signup/start', json={'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                           'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'}).get_json()
        self.assertTrue(started['authorization_url'].startswith('http://127.0.0.1:5050/practice/pay/'))
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': laptop}
        self.assertEqual(client.post('/api/v2/payment/status', json=poll).get_json()['state'], 'pending')
        self.assertIn('PRACTICE ONLY', client.get('/practice/pay/' + started['reference']).get_data(as_text=True))
        self.assertEqual(client.post('/practice/pay/%s/pay' % started['reference']).status_code, 200)
        done = client.post('/api/v2/payment/status', json=poll).get_json()
        self.assertEqual(done['state'], 'paid')
        self.assertTrue(done['account']['auto_renew'])
        self.assertEqual(client.post('/practice/pay/%s/pay' % started['reference']).status_code, 400)      # only once
        self.assertEqual(client.get('/practice/pay/nope').status_code, 404)

    def renewal_harness(self):
        practice = harness.PracticePaystack(5050)
        app = harness.build_app(practice, {'days': 0.0})
        client = app.test_client()
        laptop = client.get('/harness/laptop/A').get_json()
        started = client.post('/api/v2/signup/start', json={'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                           'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'}).get_json()
        client.post('/practice/pay/%s/pay' % started['reference'])
        client.post('/api/v2/payment/status', json={'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': laptop})
        return client

    def jump(self, client, hours):
        state = client.get('/harness/state').get_json()
        ends = dt.datetime.strptime(state['plan_ends'], '%Y-%m-%dT%H:%M:%SZ')
        days = (ends - dt.datetime.utcnow()).total_seconds() / 86400 + hours / 24 + 0.0007
        client.post('/harness/time', json={'days': days})

    def test_the_renewal_timer_button_charges_the_card_when_the_plan_ends_and_starts_a_fresh_30_days(self):
        client = self.renewal_harness()
        before = client.get('/harness/state').get_json()['plan_ends']
        self.jump(client, -72)
        self.assertEqual(client.post('/harness/run-renewals', json={}).get_json()['charged'], 0)             # 3 days early: nothing
        self.jump(client, 0)
        result = client.post('/harness/run-renewals', json={}).get_json()
        self.assertEqual((result['charged'], result['charging_enabled']), (1, True))
        state = client.get('/harness/state').get_json()
        self.assertEqual(len(state['payments']), 2)
        self.assertEqual(state['payments'][1]['source'], 'renewal')
        self.assertGreater(state['plan_ends'], before)
        self.assertEqual(state['renewals'][0]['state'], 'done')
        self.assertTrue(any('renewed' in m['subject'] for m in state['mail']))
        self.assertEqual(client.post('/harness/run-renewals', json={}).get_json()['charged'], 0)             # pressing again: nothing

    def test_a_declined_charge_is_emailed_and_retried_two_hours_later_and_then_succeeds(self):
        client = self.renewal_harness()
        self.jump(client, 0)
        result = client.post('/harness/run-renewals', json={'next': 'decline'}).get_json()
        self.assertEqual((result['failed'], result['charged']), (1, 0))
        state = client.get('/harness/state').get_json()
        self.assertEqual(state['renewals'][0]['state'], 'retrying')
        self.assertTrue(any('could not renew' in m['subject'].lower() for m in state['mail']))
        self.jump(client, 1)
        self.assertEqual(client.post('/harness/run-renewals', json={}).get_json()['charged'], 0)             # too early for the retry
        self.jump(client, 2.01)
        self.assertEqual(client.post('/harness/run-renewals', json={}).get_json()['charged'], 1)
        self.assertEqual(client.get('/harness/state').get_json()['renewals'][0]['state'], 'done')

    def test_a_lost_reply_and_a_bank_approval_request_are_handled_without_charging_twice(self):
        client = self.renewal_harness()
        self.jump(client, 0)
        self.assertEqual(client.post('/harness/run-renewals', json={'next': 'lost'}).get_json()['unclear'], 1)
        self.jump(client, 1)
        client.post('/harness/run-renewals', json={})
        state = client.get('/harness/state').get_json()
        self.assertEqual(len(state['payments']), 1)                                                          # never charged blindly
        self.assertEqual(state['renewals'][0]['attempts'][0].split(':')[1].strip().split(' ')[0], 'failed')
        client2 = self.renewal_harness()
        self.jump(client2, 0)
        client2.post('/harness/run-renewals', json={'next': 'otp'})
        mail = client2.get('/harness/state').get_json()['mail']
        self.assertTrue(any('approve the payment yourself' in m['text'] for m in mail))

    def test_a_bank_transfer_customer_gets_a_reminder_with_a_payment_link(self):
        practice = harness.PracticePaystack(5050)
        client = harness.build_app(practice, {'days': 0.0}).test_client()
        laptop = client.get('/harness/laptop/A').get_json()
        started = client.post('/api/v2/signup/start', json={'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                           'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'transfer'}).get_json()
        client.post('/practice/pay/%s/pay' % started['reference'])
        client.post('/api/v2/payment/status', json={'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': laptop})
        self.jump(client, -72)
        self.assertEqual(client.post('/harness/run-renewals', json={}).get_json()['reminders'], 1)
        mail = client.get('/harness/state').get_json()['mail']
        reminder = [m for m in mail if 'ends' in m['subject']][0]
        self.assertIn('http://127.0.0.1:5050/practice/pay/', reminder['text'])

    def test_a_declined_practice_card_changes_nothing(self):
        practice = harness.PracticePaystack(5050)
        client = harness.build_app(practice, {'days': 0.0}).test_client()
        started = client.post('/api/v2/signup/start', json={'name': 'Test Customer', 'email': 't@example.com', 'phone': '08031234567',
                                                           'pin': '48213', 'device': 'harness-test-device-1234', 'channel': 'card'}).get_json()
        client.post('/practice/pay/%s/decline' % started['reference'])
        poll = {'reference': started['reference'], 'poll_secret': started['poll_secret'], 'components': {}}
        self.assertEqual(client.post('/api/v2/payment/status', json=poll).get_json()['state'], 'failed')

    def test_the_key_can_come_from_the_launcher_and_a_live_key_is_still_refused(self):
        with mock.patch.dict(os.environ, {'PAYSTACK_TEST_SECRET_KEY': 'sk_live_' + 'x' * 20}), mock.patch('builtins.print'):
            with self.assertRaises(SystemExit) as caught:
                harness.main(['--key-from-env'])
        self.assertIn('LIVE', str(caught.exception))
        with mock.patch.dict(os.environ, {'PAYSTACK_TEST_SECRET_KEY': 'not-a-key'}), mock.patch('builtins.print'):
            with self.assertRaises(SystemExit):
                harness.main(['--key-from-env'])

    def test_live_keys_are_refused_before_anything_starts(self):
        for bad in ('sk_live_' + 'x' * 20, 'hello'):
            with mock.patch('getpass.getpass', return_value=bad), mock.patch('builtins.print'):
                with self.assertRaises(SystemExit):
                    harness.main([])
        self.assertNotIn('sk_test_', os.environ.get('PAYSTACK_SECRET_KEY', 'x') or 'x')


if __name__ == '__main__':
    unittest.main()
