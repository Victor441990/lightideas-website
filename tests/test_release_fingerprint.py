"""version.json carries a well-formed fingerprint and size, and the release helper computes them correctly."""
import hashlib
import importlib
import importlib.util
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import mongomock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load_tool():
    spec = importlib.util.spec_from_file_location('release_fingerprint', ROOT / 'tools' / 'release_fingerprint.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class VersionJsonFingerprint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only',
                                          'FLASK_SECRET_KEY': 'synthetic-release-fingerprint-secret'})
        cls.env.start()
        with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
            cls.website = importlib.import_module('app')
        cls.website.app.config['TESTING'] = True

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()

    def setUp(self):
        self.data = self.website.app.test_client().get('/laptopseal/version.json').json

    def test_version_json_has_a_well_formed_fingerprint_and_a_size(self):
        self.assertRegex(self.data['sha256'], r'^[0-9a-f]{64}$')
        self.assertIsInstance(self.data['size'], int)
        self.assertGreater(self.data['size'], 1_000_000)

    def test_the_existing_fields_the_desktop_app_reads_are_unchanged(self):
        self.assertEqual(self.data['version'], self.website.LAPTOPSEAL_LATEST_VERSION)
        self.assertEqual(self.data['url'], self.website.LAPTOPSEAL_SETUP_URL)
        self.assertTrue(self.data['notes'])

    def test_the_url_names_the_same_version_the_fingerprint_belongs_to(self):
        self.assertIn('/v' + self.data['version'] + '/', self.data['url'])

    def test_the_fingerprint_lines_in_the_source_match_what_the_route_serves(self):
        source = (ROOT / 'app.py').read_text(encoding='utf-8-sig')
        self.assertEqual(re.findall(r"LAPTOPSEAL_SETUP_SHA256 = '([0-9a-f]{64})'", source), [self.data['sha256']])
        self.assertEqual(re.findall(r'LAPTOPSEAL_SETUP_SIZE = (\d+)', source), [str(self.data['size'])])


class ReleaseTool(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.folder = tempfile.mkdtemp()
        self.path = os.path.join(self.folder, 'LaptopSeal_Setup.exe')
        self.content = os.urandom(3 * 1024 * 1024 + 17)
        with open(self.path, 'wb') as handle:
            handle.write(self.content)

    def run_tool(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = self.tool.main(['release_fingerprint.py', *args])
        return code, out.getvalue()

    def test_it_prints_the_exact_sha256_and_size_and_the_lines_to_paste(self):
        code, out = self.run_tool(self.path)
        self.assertEqual(code, 0)
        self.assertIn("LAPTOPSEAL_SETUP_SHA256 = '%s'" % hashlib.sha256(self.content).hexdigest(), out)
        self.assertIn('LAPTOPSEAL_SETUP_SIZE = %d' % len(self.content), out)

    def test_it_only_reads_the_file(self):
        before = (os.path.getmtime(self.path), os.path.getsize(self.path))
        self.run_tool(self.path)
        self.assertEqual((os.path.getmtime(self.path), os.path.getsize(self.path)), before)
        self.assertEqual(os.listdir(self.folder), ['LaptopSeal_Setup.exe'])

    def test_a_missing_file_gets_a_plain_message(self):
        code, out = self.run_tool(os.path.join(self.folder, 'nope.exe'))
        self.assertEqual(code, 2)
        self.assertIn('Give the path', out)

    def test_check_live_says_match_only_when_the_published_file_is_identical(self):
        same = (hashlib.sha256(self.content).hexdigest(), len(self.content))
        with patch.object(self.tool, 'live_fingerprint', return_value=same):
            code, out = self.run_tool(self.path, '--check-live')
        self.assertEqual(code, 0)
        self.assertIn('MATCH', out)
        with patch.object(self.tool, 'live_fingerprint', return_value=('0' * 64, len(self.content))):
            code, out = self.run_tool(self.path, '--check-live')
        self.assertEqual(code, 1)
        self.assertIn('MISMATCH', out)
        self.assertIn('Do not push', out)
        with patch.object(self.tool, 'live_fingerprint', return_value=(same[0], len(self.content) - 1)):
            self.assertEqual(self.run_tool(self.path, '--check-live')[0], 1)


class CheckUrl(ReleaseTool):
    def test_check_url_downloads_from_the_address_given_not_the_website(self):
        same = (hashlib.sha256(self.content).hexdigest(), len(self.content))
        seen = []
        with patch.object(self.tool, 'live_fingerprint', side_effect=lambda url=None: seen.append(url) or same):
            code, out = self.run_tool(self.path, '--check-url', 'https://example.test/v9/LaptopSeal_Setup.exe')
        self.assertEqual((code, seen), (0, ['https://example.test/v9/LaptopSeal_Setup.exe']))
        self.assertIn('MATCH', out)
        with patch.object(self.tool, 'live_fingerprint', side_effect=lambda url=None: seen.append(url) or same):
            self.run_tool(self.path, '--check-live')
        self.assertEqual(seen[-1], self.tool.LIVE_URL)

    def test_check_url_reports_a_mismatch_and_refuses_a_missing_address(self):
        with patch.object(self.tool, 'live_fingerprint', return_value=('f' * 64, 5)):
            code, out = self.run_tool(self.path, '--check-url', 'https://example.test/x.exe')
        self.assertEqual(code, 1)
        self.assertIn('MISMATCH', out)
        self.assertEqual(self.run_tool(self.path, '--check-url')[0], 2)
        self.assertEqual(self.run_tool(self.path, '--check-url', '--check-live')[0], 2)


if __name__ == '__main__':
    unittest.main()
