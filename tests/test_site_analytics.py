"""Our own site activity counter: what it accepts, what it stores, what it shows, and where it is (not) installed."""
import datetime as dt
import importlib
import os
import sys
import unittest
from unittest.mock import patch

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import site_analytics as sa  # noqa: E402

NOW = dt.datetime(2026, 12, 8, 14, 30, 0)               # 15:30 in Lagos on 8 December
UA = 'Mozilla/5.0 (Linux; Android 13) Chrome/120 Mobile Safari/537.36'


def event(name, key='', **extra):
    base = {'event': name, 'key': key, 'page': '/laptopseal', 'utm_source': '', 'utm_medium': '', 'utm_campaign': '', 'ref': ''}
    base.update(extra)
    return base


class CleanEventTests(unittest.TestCase):
    def test_the_four_kinds_of_event_are_accepted(self):
        self.assertEqual(sa.clean_event({'event': 'visit', 'key': 'ignored'})['key'], '')
        for plan in ('single', 'basic', 'business', 'unlimited'):
            self.assertEqual(sa.clean_event({'event': 'plan_click', 'key': plan})['key'], plan)
        self.assertEqual(sa.clean_event({'event': 'download_click', 'key': 'laptopseal'})['key'], 'laptopseal')
        for key in ('whatsapp', 'phone', 'email', 'out:www.tiktok.com'):
            self.assertEqual(sa.clean_event({'event': 'link_click', 'key': key})['key'], key)

    def test_anything_else_is_refused(self):
        for bad in (None, 'text', 5, [], {}, {'event': 'purchase'}, {'event': 'plan_click', 'key': 'gold'},
                    {'event': 'plan_click'}, {'event': 'download_click', 'key': 'other'}, {'event': 'link_click', 'key': ''},
                    {'event': 'link_click', 'key': '<script>'}, {'event': 'link_click', 'key': 'a b'},
                    {'event': 'link_click', 'key': 'x' * 200}, {'event': 'link_click', 'key': 'person@example.com'},
                    {'event': ['visit']}, {'event': 'plan_click', 'key': ['basic']}):
            self.assertIsNone(sa.clean_event(bad), bad)

    def test_the_page_is_a_path_only_so_a_secret_in_an_address_is_never_kept(self):
        for given, kept in (('/laptopseal', '/laptopseal'), ('/laptopseal?utm_source=x&token=SECRET', '/laptopseal'),
                            ('/laptopseal/vendor/link#t=SECRETTOKEN', '/laptopseal/vendor/link'),
                            ('/a/b-c_d.html?x=1#y', '/a/b-c_d.html'), ('https://evil.example/x', ''), ('laptopseal', ''),
                            ('/with space', ''), ('/' + 'a' * 200, ''), (None, ''), (5, '')):
            self.assertEqual(sa.clean_event({'event': 'visit', 'page': given})['page'], kept, given)
        stored = repr(sa.clean_event({'event': 'visit', 'page': '/x?token=SECRET#t=ALSOSECRET'}))
        self.assertNotIn('SECRET', stored)

    def test_campaign_tags_are_lowercased_and_junk_is_dropped(self):
        got = sa.clean_event({'event': 'visit', 'utm_source': ' Broadcast ', 'utm_medium': 'WhatsApp', 'utm_campaign': 'Vendor_Demo'})
        self.assertEqual((got['utm_source'], got['utm_medium'], got['utm_campaign']), ('broadcast', 'whatsapp', 'vendor_demo'))
        junk = sa.clean_event({'event': 'visit', 'utm_source': '<img src=x>', 'utm_medium': 'a b', 'utm_campaign': 'x' * 80})
        self.assertEqual((junk['utm_source'], junk['utm_medium'], junk['utm_campaign']), ('', '', ''))

    def test_the_referrer_is_only_a_website_name_and_our_own_site_is_not_a_referrer(self):
        own = 'lightideastechnology.com.ng'
        for given, kept in (('www.tiktok.com', 'www.tiktok.com'), ('https://l.facebook.com/l.php?u=secret', 'l.facebook.com'),
                            ('www.tiktok.com/@somebody/video/1?secret=1', 'www.tiktok.com'), ('instagram.com:443/x', 'instagram.com'),
                            ('lightideastechnology.com.ng', ''), ('https://www.lightideastechnology.com.ng/x', ''),
                            ('', ''), ('not a host!', ''), (None, ''), ('x' * 300, '')):
            self.assertEqual(sa.clean_event({'event': 'visit', 'ref': given}, own)['ref'], kept, given)

    def test_unknown_fields_are_ignored_and_nothing_personal_can_be_stored(self):
        got = sa.clean_event({'event': 'visit', 'ip': '1.2.3.4', 'email': 'a@b.com', 'user_agent': 'x', 'cookie': 'c', 'name': 'n'})
        self.assertEqual(set(got), {'event', 'key', 'page', 'utm_source', 'utm_medium', 'utm_campaign', 'ref'})


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()['t']
        sa.ensure_indexes(self.db)

    def add(self, name, key='', minutes_ago=0, now=NOW, **extra):
        sa.record_event(self.db, event(name, key, **extra), now - dt.timedelta(minutes=minutes_ago))

    def test_an_empty_site_shows_zeros_and_all_four_plans_with_their_real_prices(self):
        data = sa.summarize(self.db, NOW)
        self.assertEqual([(p['id'], p['price_naira'], p['clicks']) for p in data['plans']],
                         [('single', 2000, 0), ('basic', 8000, 0), ('business', 30000, 0), ('unlimited', 60000, 0)])
        self.assertEqual((data['visits']['count'], data['download']['clicks'], data['plan_clicks_total']), (0, 0, 0))
        self.assertEqual((data['links'], data['sources'], data['recent']), ([], [], []))
        self.assertEqual(len(data['daily']), 7)

    def test_each_price_button_is_counted_separately(self):
        for plan, times in (('single', 1), ('basic', 3), ('business', 2), ('unlimited', 5)):
            for _ in range(times):
                self.add('plan_click', plan)
        counts = {p['id']: p['clicks'] for p in sa.summarize(self.db, NOW)['plans']}
        self.assertEqual(counts, {'single': 1, 'basic': 3, 'business': 2, 'unlimited': 5})
        self.assertEqual(sa.summarize(self.db, NOW)['plan_clicks_total'], 11)

    def test_downloads_and_visits_are_counted(self):
        for _ in range(4): self.add('download_click', 'laptopseal')
        for _ in range(7): self.add('visit')
        data = sa.summarize(self.db, NOW)
        self.assertEqual((data['download']['clicks'], data['visits']['count']), (4, 7))

    def test_the_ranges_are_today_7_days_30_days_and_all_time(self):
        self.add('plan_click', 'basic', minutes_ago=10)                     # today
        self.add('plan_click', 'basic', minutes_ago=24 * 60 * 3)           # 3 days ago
        self.add('plan_click', 'basic', minutes_ago=24 * 60 * 20)          # 20 days ago
        self.add('plan_click', 'basic', minutes_ago=24 * 60 * 90)          # 90 days ago
        got = {r: [p for p in sa.summarize(self.db, NOW, r)['plans'] if p['id'] == 'basic'][0]['clicks'] for r in sa.RANGES}
        self.assertEqual(got, {'today': 1, '7d': 2, '30d': 3, 'all': 4})
        self.assertEqual(sa.summarize(self.db, NOW, 'all')['since'], None)

    def test_a_day_starts_at_midnight_in_lagos_not_in_utc(self):
        # 23:30 UTC on 7 Dec is 00:30 in Lagos on 8 Dec: that click belongs to "today" (8 Dec).
        # 22:30 UTC on 7 Dec is 23:30 in Lagos on 7 Dec: that click belongs to yesterday.
        self.add('visit', now=dt.datetime(2026, 12, 7, 23, 30))
        self.add('visit', now=dt.datetime(2026, 12, 7, 22, 30))
        today = sa.summarize(self.db, NOW, 'today')
        self.assertEqual(today['visits']['count'], 1)
        self.assertEqual(sa.range_start(NOW, 'today'), dt.datetime(2026, 12, 7, 23, 0))
        days = {d['day']: d['visits'] for d in today['daily']}
        self.assertEqual((days['2026-12-08'], days['2026-12-07']), (1, 1))
        self.assertEqual(today['daily'][-1]['day'], '2026-12-08')            # oldest first, today last

    def test_unknown_ranges_fall_back_to_today(self):
        self.assertEqual(sa.summarize(self.db, NOW, 'forever')['range'], 'today')

    def test_where_visitors_came_from_is_grouped_and_named(self):
        for _ in range(3): self.add('visit', utm_source='broadcast', utm_medium='whatsapp', utm_campaign='vendor_demo')
        self.add('plan_click', 'basic', utm_source='broadcast', utm_medium='whatsapp', utm_campaign='vendor_demo')
        self.add('download_click', 'laptopseal', utm_source='broadcast', utm_medium='whatsapp', utm_campaign='vendor_demo')
        for _ in range(2): self.add('visit', ref='www.tiktok.com')
        self.add('visit')
        rows = {r['source']: r for r in sa.summarize(self.db, NOW)['sources']}
        self.assertEqual((rows['broadcast / whatsapp / vendor_demo']['visits'], rows['broadcast / whatsapp / vendor_demo']['plan_clicks'],
                          rows['broadcast / whatsapp / vendor_demo']['download_clicks']), (3, 1, 1))
        self.assertEqual(rows['www.tiktok.com']['visits'], 2)
        self.assertEqual(rows['direct']['visits'], 1)
        self.assertEqual(sa.summarize(self.db, NOW)['sources'][0]['source'], 'broadcast / whatsapp / vendor_demo')   # busiest first

    def test_link_clicks_from_the_site_and_from_the_old_links_page_are_in_one_list(self):
        for _ in range(2): self.add('link_click', 'whatsapp')
        self.add('link_click', 'out:www.tiktok.com')
        for link, when in (('whatsapp', NOW), ('whatsapp', NOW), ('telegram', NOW), ('website', NOW - dt.timedelta(days=40))):
            self.db.click_log.insert_one({'link': link, 'source': 'links_page', 'ts': when.isoformat()})
        today = {(r['where'], r['key']): r['clicks'] for r in sa.summarize(self.db, NOW, 'today')['links']}
        self.assertEqual(today, {('site', 'whatsapp'): 2, ('site', 'out:www.tiktok.com'): 1,
                                 ('links page', 'whatsapp'): 2, ('links page', 'telegram'): 1})
        alltime = {(r['where'], r['key']): r['clicks'] for r in sa.summarize(self.db, NOW, 'all')['links']}
        self.assertEqual(alltime[('links page', 'website')], 1)                 # the old counter's older clicks are included
        labels = {r['label'] for r in sa.summarize(self.db, NOW, 'today')['links']}
        self.assertIn('WhatsApp community', labels)

    def test_the_live_feed_is_the_newest_25_and_named_in_words(self):
        for n in range(30):
            self.add('plan_click', 'basic', minutes_ago=n)
        recent = sa.summarize(self.db, NOW)['recent']
        self.assertEqual(len(recent), 25)
        self.assertEqual(recent[0]['at'], NOW.isoformat() + 'Z')
        self.assertEqual([r['at'] for r in recent], sorted((r['at'] for r in recent), reverse=True))
        self.assertEqual(recent[0]['source'], 'direct')

    def test_every_event_is_stored_without_any_personal_detail(self):
        self.add('plan_click', 'basic', utm_source='broadcast')
        stored = self.db.site_events.find_one({})
        self.assertEqual(set(stored), {'_id', 'ts', 'event', 'key', 'page', 'utm_source', 'utm_medium', 'utm_campaign', 'ref'})

    def test_old_events_are_cleaned_up_automatically(self):
        info = self.db.site_events.index_information()
        self.assertEqual(info['site_events_ttl']['expireAfterSeconds'], sa.RETENTION_DAYS * 86400)


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        # The test database deletes 'expired' entries by the REAL clock; these tests use a fixed pretend date,
        # so freeze that clock or they start failing as the real date moves on.
        freeze = patch('mongomock.utcnow', return_value=NOW)
        freeze.start()
        self.addCleanup(freeze.stop)
        self.db = mongomock.MongoClient()['t']
        sa.ensure_indexes(self.db)

    def test_a_sender_is_allowed_up_to_the_limit_and_then_blocked_until_the_hour_is_up(self):
        results = [sa.allow(self.db, '203.0.113.9', 'salt', NOW, limit=3) for _ in range(5)]
        self.assertEqual(results, [True, True, True, False, False])
        later = NOW + sa.RATE_WINDOW + dt.timedelta(seconds=1)
        self.assertTrue(sa.allow(self.db, '203.0.113.9', 'salt', later, limit=3))          # a new hour starts fresh

    def test_senders_are_counted_separately(self):
        for _ in range(3):
            sa.allow(self.db, '203.0.113.9', 'salt', NOW, limit=3)
        self.assertFalse(sa.allow(self.db, '203.0.113.9', 'salt', NOW, limit=3))
        self.assertTrue(sa.allow(self.db, '203.0.113.10', 'salt', NOW, limit=3))

    def test_the_address_is_only_kept_as_a_one_way_hash_that_expires(self):
        sa.allow(self.db, '203.0.113.9', 'salt', NOW)
        stored = repr(list(self.db.site_rate_limits.find({})))
        self.assertNotIn('203.0.113.9', stored)
        self.assertEqual(self.db.site_rate_limits.index_information()['site_rate_limits_ttl']['expireAfterSeconds'], 0)
        self.assertEqual(len(self.db.site_rate_limits.find_one({})['_id']), 32)

    def test_the_limit_is_generous_enough_for_many_phones_behind_one_mobile_network_address(self):
        self.assertGreaterEqual(sa.RATE_LIMIT, 3000)


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only', 'FLASK_SECRET_KEY': 'synthetic-analytics-secret'})
        cls.env.start()
        cls.imported_here = 'app' not in sys.modules
        with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
            cls.backend = importlib.import_module('app')
        cls.backend.app.config['TESTING'] = True
        # Another test file may have loaded the app first, against a real database address. Always use an
        # in-memory database here, exactly as the other test files do.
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
        for name in ('site_events', 'site_rate_limits', 'click_log'):
            self.db[name].delete_many({})
        self.backend._ANALYTICS_STATE['indexed'] = False

    def post(self, payload, client=None, **kwargs):
        kwargs.setdefault('headers', {'User-Agent': UA})
        return (client or self.client).post('/api/site-activity/event', json=payload, **kwargs)

    def admin(self):
        with self.client.session_transaction() as session:
            session['admin_logged_in'] = True

    def test_a_click_is_counted_and_nothing_is_sent_back(self):
        reply = self.post({'event': 'plan_click', 'key': 'basic', 'page': '/laptopseal', 'utm_source': 'Broadcast'})
        self.assertEqual((reply.status_code, reply.data), (204, b''))
        stored = self.db.site_events.find_one({})
        self.assertEqual((stored['event'], stored['key'], stored['page'], stored['utm_source']), ('plan_click', 'basic', '/laptopseal', 'broadcast'))
        self.assertEqual(self.db.site_events.count_documents({}), 1)

    def test_no_ip_address_browser_detail_or_cookie_is_stored(self):
        self.post({'event': 'visit'}, environ_overrides={'REMOTE_ADDR': '198.51.100.77'},
                  headers={'User-Agent': UA, 'Cookie': 'tracking=abc123'})
        text = repr(list(self.db.site_events.find({})))
        for private in ('198.51.100.77', 'Mozilla', 'Android', 'abc123', 'tracking'):
            self.assertNotIn(private, text)

    def test_sendbeacon_style_requests_work(self):
        # navigator.sendBeacon posts the JSON with whatever content type the page gave it
        reply = self.client.post('/api/site-activity/event', data='{"event":"download_click","key":"laptopseal","page":"/laptopseal"}',
                                 content_type='text/plain;charset=UTF-8', headers={'User-Agent': UA})
        self.assertEqual(reply.status_code, 204)
        self.assertEqual(self.db.site_events.count_documents({'event': 'download_click'}), 1)

    def test_bad_requests_are_refused_and_store_nothing(self):
        self.assertEqual(self.post({'event': 'plan_click', 'key': 'gold'}).status_code, 400)
        self.assertEqual(self.post({'event': 'nonsense'}).status_code, 400)
        self.assertEqual(self.client.post('/api/site-activity/event', data='not json', content_type='text/plain', headers={'User-Agent': UA}).status_code, 400)
        self.assertEqual(self.post({'event': 'visit', 'pad': 'x' * 3000}).status_code, 413)
        self.assertEqual(self.post({'event': 'visit'}, headers={'User-Agent': UA, 'Origin': 'https://evil.example'}).status_code, 403)
        self.assertEqual(self.db.site_events.count_documents({}), 0)

    def test_your_own_admin_clicks_and_robots_are_not_counted(self):
        self.admin()
        self.assertEqual(self.post({'event': 'visit'}).status_code, 204)
        self.assertEqual(self.db.site_events.count_documents({}), 0)
        stranger = self.backend.app.test_client()
        for agent in ('Googlebot/2.1', 'facebookexternalhit/1.1', 'WhatsApp link preview', 'curl/8.0', 'HeadlessChrome/120', 'python-requests/2.31', ''):
            self.post({'event': 'visit'}, client=stranger, headers={'User-Agent': agent} if agent else {})
        # an empty User-Agent is not a robot by itself: only the last (no header at all) request is counted
        self.assertEqual(self.db.site_events.count_documents({}), 1)
        self.post({'event': 'visit'}, client=stranger)
        self.assertEqual(self.db.site_events.count_documents({}), 2)

    def test_one_address_cannot_flood_the_counter(self):
        with patch.object(self.backend.site_analytics, 'allow', return_value=False):
            self.assertEqual(self.post({'event': 'visit'}).status_code, 204)          # looks the same to the sender
        self.assertEqual(self.db.site_events.count_documents({}), 0)
        with patch.object(self.backend.site_analytics, 'RATE_LIMIT', 3):
            for _ in range(6):
                self.post({'event': 'visit'})
        self.assertEqual(self.db.site_events.count_documents({}), 3)

    def test_the_counter_works_with_no_licence_settings_at_all(self):
        # It once borrowed the vendor limiter, which needs LAPTOPSEAL_LICENSE_PEPPER: without it nothing was recorded.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('LAPTOPSEAL_LICENSE_PEPPER', None)
            self.assertEqual(self.post({'event': 'plan_click', 'key': 'single'}).status_code, 204)
        self.assertEqual(self.db.site_events.count_documents({'event': 'plan_click'}), 1)

    def test_a_database_problem_never_breaks_the_page(self):
        with patch.object(self.backend.site_analytics, 'record_event', side_effect=RuntimeError('db down')):
            self.assertEqual(self.post({'event': 'visit'}).status_code, 204)

    def test_the_indexes_are_made_once_on_first_use(self):
        self.post({'event': 'visit'})
        self.assertIn('site_events_ttl', self.db.site_events.index_information())
        self.assertTrue(self.backend._ANALYTICS_STATE['indexed'])

    def test_the_summary_is_for_the_admin_only_and_is_never_cached(self):
        self.assertEqual(self.client.get('/api/site-activity/summary').status_code, 401)
        self.post({'event': 'plan_click', 'key': 'unlimited'})
        self.admin()
        reply = self.client.get('/api/site-activity/summary?range=today')
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.headers['Cache-Control'], 'no-store')
        self.assertEqual({p['id']: p['clicks'] for p in reply.json['plans']}, {'single': 0, 'basic': 0, 'business': 0, 'unlimited': 1})
        self.assertEqual(self.client.get('/api/site-activity/summary?range=bogus').json['range'], 'today')

    def test_a_new_click_shows_up_in_the_very_next_summary(self):
        self.admin()
        first = self.client.get('/api/site-activity/summary').json
        stranger = self.backend.app.test_client()
        self.post({'event': 'download_click', 'key': 'laptopseal'}, client=stranger)
        second = self.client.get('/api/site-activity/summary').json
        self.assertEqual((first['download']['clicks'], second['download']['clicks']), (0, 1))
        self.assertEqual(second['recent'][0]['event'], 'download_click')


class WhereItIsInstalledTests(unittest.TestCase):
    """The counter is on the public pages and NOT on any page that carries a secret."""

    @classmethod
    def setUpClass(cls):
        RouteTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        RouteTests.tearDownClass.__func__(cls)

    def setUp(self):
        self.client = self.backend.app.test_client()

    def page(self, path):
        reply = self.client.get(path, follow_redirects=False)
        return reply.status_code, reply.get_data(as_text=True)

    def test_the_eight_public_pages_carry_the_counter(self):
        for path in ('/', '/catalog', '/laptopseal', '/guide', '/terms', '/join', '/links', '/save'):
            status, html = self.page(path)
            if status == 200:
                self.assertIn('/static/js/site-activity.js', html, path)
        self.assertEqual(sum(1 for p in ('/', '/laptopseal', '/guide', '/terms', '/join', '/links')
                             if self.page(p)[0] == 200), 6)

    def test_pages_with_keys_links_or_private_details_do_not_carry_it(self):
        for path in ('/laptopseal/vendor', '/laptopseal/vendor/link', '/laptopseal/vendor/purchase', '/laptopseal/vendor/confirmation',
                     '/laptopseal/activate', '/victor-admin', '/victor-admin/laptopseal'):
            status, html = self.page(path)
            self.assertNotIn('/static/js/site-activity.js', html, path)
        import pathlib
        carriers = {p.name for p in (pathlib.Path(__file__).resolve().parents[1] / 'templates').glob('*.html')
                    if '/static/js/site-activity.js' in p.read_text(encoding='utf-8-sig')}
        self.assertEqual(carriers, {'index.html', 'catalog.html', 'laptopseal.html', 'laptopseal_v2.html', 'guide.html', 'terms.html', 'terms_legacy.html',
                                    'save.html', 'join.html', 'links.html'})      # laptopseal_v2.html: the public 2.0 page, no secrets

    def test_each_price_button_names_its_plan_and_the_download_links_say_so(self):
        with patch.object(self.backend, '_vendor_checkout_enabled', return_value=True):
            html = self.page('/laptopseal')[1]
        import re
        buttons = re.findall(r'<a class="buy-btn" href="/laptopseal/vendor/purchase\?plan=(\w+)" data-track-event="plan_click" data-track-key="(\w+)">', html)
        self.assertEqual(sorted(buttons), [('basic', 'basic'), ('business', 'business'), ('single', 'single'), ('unlimited', 'unlimited')])
        self.assertIn('href="/laptopseal/download" data-track-event="download_click" data-track-key="laptopseal"', html)
        for path in ('/', '/links'):
            self.assertIn('data-track-event="download_click" data-track-key="laptopseal"', self.page(path)[1], path)

    def test_the_admin_dashboard_has_the_live_page_and_it_replaces_the_old_sidebar_entry(self):
        with self.client.session_transaction() as session:
            session['admin_logged_in'] = True
        html = self.client.get('/victor-admin/dashboard').get_data(as_text=True)
        for text in ('Site Activity (live)', "showPage('siteactivity');startSiteActivity()", '/api/site-activity/summary',
                     'id="page-siteactivity"', 'utm_source=broadcast'):
            self.assertIn(text, html)
        self.assertNotIn("showPage('linkstats');loadLinkStats()", html)


if __name__ == '__main__':
    unittest.main()
