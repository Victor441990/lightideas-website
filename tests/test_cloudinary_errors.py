"""Photo/video upload errors never show or log a credential, and /api/admin/cloudinary_check explains a wrong setup.

Every key and secret in here is made up. Nothing contacts Cloudinary.
"""
import importlib
import io
import os
import sys
import unittest
from unittest.mock import patch

import mongomock

FAKE_SECRET = 'AbCdEfGhIjKlMnOpQrStUvWxYz1'            # 27 characters, the shape of a Cloudinary API secret
FAKE_KEY = '123456789012345'                           # 15 digits, the shape of a Cloudinary API key
CSRF = 'synthetic-admin-csrf'


class CloudinaryErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {
            'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only', 'FLASK_SECRET_KEY': 'synthetic-cloudinary-test-secret',
            'CLOUDINARY_CLOUD_NAME': 'fake-cloud', 'CLOUDINARY_API_KEY': FAKE_KEY, 'CLOUDINARY_API_SECRET': FAKE_SECRET})
        cls.env.start()
        # The shared `app` module reads some settings once, when it is first imported. If this file is the first
        # to import it, take it back out afterwards so the next test file imports it with ITS OWN settings.
        cls.imported_here = 'app' not in sys.modules
        with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
            cls.backend = importlib.import_module('app')
        cls.backend.app.config['TESTING'] = True

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        if cls.imported_here:
            sys.modules.pop('app', None)

    def setUp(self):
        self.client = self.backend.app.test_client()

    def admin(self):
        with self.client.session_transaction() as session:
            session['admin_logged_in'] = True
            session['csrf_token'] = CSRF

    def upload(self, endpoint='/api/upload_media', **kwargs):
        if endpoint == '/api/upload_image':
            return self.client.post(endpoint, json={'image': 'data:image/png;base64,AAAA'}, headers={'X-CSRF-Token': CSRF})
        return self.client.post(endpoint, data={'file': (io.BytesIO(b'x'), 'p.jpg'), 'type': 'photo'},
                                headers={'X-CSRF-Token': CSRF})

    # -- the message that was shown to you --------------------------------------------------------------

    def test_an_invalid_key_error_never_puts_the_value_on_screen_or_in_the_log(self):
        self.admin()
        for endpoint, target in (('/api/upload_media', 'cloudinary.uploader.upload'),
                                 ('/api/upload_image', 'cloudinary.uploader.upload')):
            with patch(target, side_effect=Exception('Invalid api_key ' + FAKE_SECRET)), \
                 self.assertLogs(self.backend.app.logger, level='ERROR') as logged:
                reply = self.upload(endpoint)
            self.assertEqual(reply.status_code, 500)
            shown = reply.get_data(as_text=True)
            self.assertNotIn(FAKE_SECRET, shown, endpoint)
            self.assertNotIn(FAKE_SECRET, ' '.join(logged.output), endpoint)
            self.assertIn('CLOUDINARY_API_KEY', reply.json['error'])             # says what to fix instead
            self.assertIn('/api/admin/cloudinary_check', reply.json['error'])

    def test_the_configured_secret_and_key_are_masked_wherever_they_appear_in_an_error(self):
        safe = self.backend._cloudinary_safe_error
        for raw in ('Something odd happened with ' + FAKE_SECRET + ' inside',
                    'Request failed for key ' + FAKE_KEY + ' (cloud fake-cloud)'):
            text = safe(Exception(raw))
            self.assertNotIn(FAKE_SECRET, text)
            self.assertNotIn(FAKE_KEY, text)
            self.assertIn('[hidden]', text)

    def test_a_bad_signature_error_is_explained_without_the_signature(self):
        text = self.backend._cloudinary_safe_error(Exception(
            "Invalid Signature " + 'a1b2c3d4' * 5 + ". String to sign - 'timestamp=1'."))
        self.assertIn('CLOUDINARY_API_SECRET', text)
        self.assertNotIn('a1b2c3d4a1b2c3d4', text)

    def test_ordinary_upload_errors_still_show_their_helpful_wording(self):
        safe = self.backend._cloudinary_safe_error
        self.assertEqual(safe(Exception('File size too large. Got 20971520. Maximum is 10485760.')),
                         'File size too large. Got 20971520. Maximum is 10485760.')
        self.assertEqual(safe(Exception('Invalid image file')), 'Invalid image file')
        self.assertLessEqual(len(safe(Exception('x' * 5000))), 300)

    def test_a_good_upload_is_unchanged(self):
        self.admin()
        with patch('cloudinary.uploader.upload', return_value={'secure_url': 'https://res.cloudinary.test/p.jpg'}):
            reply = self.upload('/api/upload_media')
        self.assertEqual((reply.status_code, reply.json), (200, {'success': True, 'url': 'https://res.cloudinary.test/p.jpg'}))

    def test_uploads_still_need_the_admin_login(self):
        self.assertEqual(self.client.post('/api/upload_media', data={'file': (io.BytesIO(b'x'), 'p.jpg')}).status_code, 401)

    # -- the new check page -----------------------------------------------------------------------------

    def check(self, env=None, ping=None):
        self.admin()
        with patch.dict(os.environ, env or {}), patch('cloudinary.api.ping', **(ping or {'return_value': {'status': 'ok'}})):
            return self.client.get('/api/admin/cloudinary_check')

    def test_the_check_page_is_for_the_admin_only(self):
        self.assertEqual(self.client.get('/api/admin/cloudinary_check').status_code, 401)

    def test_a_correct_setup_reports_working_and_shows_no_values(self):
        reply = self.check()
        self.assertEqual(reply.status_code, 200)
        self.assertTrue(reply.json['success'])
        self.assertEqual((reply.json['connection'], reply.json['problems']), ('ok', []))
        self.assertTrue(reply.json['api_key_is_15_digits'])
        for secret in (FAKE_KEY, FAKE_SECRET):
            self.assertNotIn(secret, reply.get_data(as_text=True))

    def test_the_secret_saved_in_the_key_setting_is_recognised_and_explained(self):
        # Exactly the mistake that produced "Invalid api_key <secret>": the long secret where the 15-digit key belongs.
        reply = self.check({'CLOUDINARY_API_KEY': FAKE_SECRET})
        self.assertFalse(reply.json['success'])
        self.assertFalse(reply.json['api_key_is_15_digits'])
        self.assertIn('27 characters and contains letters', reply.json['message'])
        self.assertIn('not the long API Secret', reply.json['message'])
        self.assertEqual(reply.json['connection'], 'not tried')                   # it does not even send the wrong value anywhere
        self.assertNotIn(FAKE_SECRET, reply.get_data(as_text=True))

    def test_missing_and_swapped_settings_are_each_named(self):
        for env, expected in (({'CLOUDINARY_API_KEY': ''}, 'CLOUDINARY_API_KEY is not set'),
                              ({'CLOUDINARY_API_SECRET': ''}, 'CLOUDINARY_API_SECRET is not set'),
                              ({'CLOUDINARY_CLOUD_NAME': ''}, 'CLOUDINARY_CLOUD_NAME is not set'),
                              ({'CLOUDINARY_API_SECRET': FAKE_KEY}, 'API_SECRET looks like a 15-digit key')):
            reply = self.check(env)
            self.assertFalse(reply.json['success'], env)
            self.assertIn(expected, reply.json['message'], env)

    def test_a_pair_cloudinary_refuses_is_reported_without_echoing_anything(self):
        reply = self.check(ping={'side_effect': Exception('Invalid api_key ' + FAKE_KEY)})
        self.assertFalse(reply.json['success'])
        self.assertTrue(reply.json['connection'].startswith('failed: Cloudinary rejected'))
        self.assertIn('did not accept the saved key and secret together', reply.json['message'])
        self.assertNotIn(FAKE_KEY, reply.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()
