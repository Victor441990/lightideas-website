"""The Phase 0 Paystack check script: refuses live keys, never prints the key, and reports what it finds."""
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'tools'))
import paystack_phase0_check as check  # noqa: E402

TEST_KEY = 'sk_test_' + 'a1b2c3d4e5f6a7b8c9d0e1f2'


def fake_call_factory(reusable=True):
    calls = []

    def fake_call(key, method, path, payload=None):
        calls.append((method, path))
        if path == '/transaction/initialize':
            return 200, {'status': True, 'data': {'authorization_url': 'https://checkout.paystack.com/abc'}}
        if path.startswith('/transaction/verify/'):
            declined = 'declined' in path
            return 200, {'status': True, 'data': {
                'status': 'failed' if declined else 'success', 'gateway_response': 'Declined' if declined else 'Successful',
                'channel': 'card', 'amount': 200000, 'paid_at': '2026-12-09T10:00:00.000Z',
                'authorization': {} if declined else {
                    'authorization_code': 'AUTH_secretvalue123456', 'reusable': reusable, 'card_type': 'visa',
                    'brand': 'visa', 'bank': 'TEST BANK', 'country_code': 'NG', 'signature': 'SIG_x'}}}
        if path == '/transaction/charge_authorization':
            return 200, {'status': True, 'message': 'Charge attempted', 'data': {'status': 'success', 'gateway_response': 'Approved'}}
        raise AssertionError(path)
    return fake_call, calls


class Phase0CheckTests(unittest.TestCase):
    def run_script(self, key, answers=None, reusable=True):
        fake_call, calls = fake_call_factory(reusable)
        out = io.StringIO()
        with mock.patch.object(check, 'call', fake_call), mock.patch('getpass.getpass', return_value=key), \
                mock.patch('builtins.input', side_effect=answers or ['', '', 'n']), \
                mock.patch.object(check.time, 'sleep'), contextlib.redirect_stdout(out):
            try:
                check.main()
                error = None
            except SystemExit as exc:
                error = str(exc)
        return out.getvalue(), calls, error

    def test_live_key_is_refused_before_any_network_call(self):
        output, calls, error = self.run_script('sk_live_' + 'x' * 20)
        self.assertIn('LIVE', error)
        self.assertEqual(calls, [])

    def test_non_key_is_refused(self):
        _output, calls, error = self.run_script('hello')
        self.assertIn('does not look like', error)
        self.assertEqual(calls, [])

    def test_full_run_reports_reusable_card_and_recharge_without_leaking_secrets(self):
        output, calls, error = self.run_script(TEST_KEY)
        self.assertIsNone(error)
        summary = json.loads(output[output.index('{'):])
        self.assertTrue(summary['1_first_card_payment']['card_reusable'])
        self.assertEqual(summary['2_charge_saved_card']['transaction_status'], 'success')
        self.assertEqual(summary['3_declined_card']['transaction_status'], 'failed')
        self.assertIn(('POST', '/transaction/charge_authorization'), calls)
        self.assertNotIn(TEST_KEY, output)
        self.assertNotIn('AUTH_secretvalue123456', output)
        self.assertNotIn('SIG_x', output)

    def test_card_that_is_not_reusable_is_not_recharged(self):
        output, calls, error = self.run_script(TEST_KEY, reusable=False)
        self.assertIsNone(error)
        self.assertNotIn(('POST', '/transaction/charge_authorization'), calls)
        self.assertIn('SKIPPED', output)


if __name__ == '__main__':
    unittest.main()
