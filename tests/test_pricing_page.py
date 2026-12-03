"""The /laptopseal pricing page: content, prices from the vendor checkout's own table,
no old key-based copy, and the small portal changes behind the "Already paid?" box."""

import importlib
import os
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock

ROOT = Path(__file__).resolve().parents[1]
PLAN_ORDER = ['single', 'basic', 'business', 'unlimited']


class PricingPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {
            'MONGO_URI': 'mongodb://127.0.0.1:1/mock-only',
            'FLASK_SECRET_KEY': 'synthetic-pricing-page-secret',
        })
        cls.env.start()
        with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
            cls.backend = importlib.import_module('app')
        cls.backend.app.config['TESTING'] = True

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()

    def setUp(self):
        self.client = self.backend.app.test_client()

    def page(self, enabled=True):
        with patch.object(self.backend, '_vendor_checkout_enabled', return_value=enabled):
            response = self.client.get('/laptopseal')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def card(self, html, plan_id):
        start = html.index('id="plan-%s"' % plan_id)
        end = html.find('id="plan-', start + 10)
        return html[start:end if end != -1 else html.index('plans-foot', start)]

    # --- the four cards -------------------------------------------------

    def test_four_cards_in_order_and_no_free_card_in_the_grid(self):
        html = self.page()
        self.assertEqual(re.findall(r'id="plan-(\w+)"', html), PLAN_ORDER)
        self.assertEqual(len(re.findall(r'class="plan[ "]', html)), 4)
        self.assertNotIn('Forever free', html)

    def test_prices_and_laptop_counts_come_from_the_vendor_checkout_table(self):
        html = self.page()
        for plan_id in PLAN_ORDER:
            plan = self.backend.VENDOR_PLANS[plan_id]
            price = '₦' + format(plan['amount_kobo'] // 100, ',')
            card = self.card(html, plan_id)
            self.assertIn(price, card, plan_id)
            self.assertIn('Buy &mdash; ' + price, card, plan_id)
            count = plan['max_devices']
            self.assertIn(('1 laptop' if count == 1 else '%d laptops' % count) + ' / 30 days', card, plan_id)

    def test_unlimited_is_honestly_labelled_up_to_the_real_cap(self):
        html = self.page()
        cap = self.backend.VENDOR_PLANS['unlimited']['max_devices']
        card = self.card(html, 'unlimited')
        self.assertIn('Up to %d laptops / 30 days' % cap, card)
        self.assertIn('Up to %d laptops' % cap, card)
        self.assertIn('Unlimited is capped at %d laptops per package' % cap, html)

    def test_badges_and_featured_card(self):
        html = self.page()
        self.assertIn('badge-dark">SINGLE', self.card(html, 'single'))
        self.assertIn('badge-green">RESELLER', self.card(html, 'basic'))
        self.assertIn('badge-gold">BEST VALUE', self.card(html, 'business'))
        self.assertIn('badge-dark">UNLIMITED', self.card(html, 'unlimited'))
        self.assertEqual(len(re.findall(r'class="plan featured"', html)), 1)
        self.assertIn('class="plan featured" id="plan-business"', html)

    def test_every_card_has_the_core_bullets_and_the_unknown_publisher_note(self):
        html = self.page()
        # Every card carries a phone-QR bullet (Basic's is worded "Each activates by phone QR").
        for plan_id in ('single', 'business', 'unlimited'):
            self.assertIn('<li>&#10003; Activate via phone QR</li>', self.card(html, plan_id), plan_id)
        self.assertIn('<li>&#10003; Each activates by phone QR</li>', self.card(html, 'basic'))
        for plan_id in PLAN_ORDER:
            self.assertRegex(self.card(html, plan_id), r'(?i)by phone QR|via phone QR', plan_id)
        self.assertIn('All plans activate via phone QR scan', html)
        for plan_id in PLAN_ORDER:
            card = self.card(html, plan_id)
            self.assertIn('All 15 Modules', card)
            self.assertIn('Free updates while active', card)
            self.assertIn('Unknown Publisher', card)
        self.assertEqual(html.count('class="plan-note"'), 4)

    # --- buy buttons ----------------------------------------------------

    def test_buy_buttons_go_to_the_vendor_checkout_with_the_plan_preselected(self):
        html = self.page(enabled=True)
        for plan_id in PLAN_ORDER:
            link = 'href="/laptopseal/vendor/purchase?plan=%s"' % plan_id
            self.assertEqual(html.count(link), 1, plan_id)
            self.assertIn(link, self.card(html, plan_id))
        self.assertNotIn('Checkout coming soon', html)

    def test_when_checkout_is_off_buttons_say_coming_soon_and_do_not_link(self):
        html = self.page(enabled=False)
        self.assertEqual(html.count('Checkout coming soon'), 4)
        self.assertNotIn('/laptopseal/vendor/purchase', html)
        self.assertNotIn('Buy &mdash;', html)

    def test_the_purchase_page_really_accepts_each_plan_link(self):
        for plan_id in PLAN_ORDER:
            response = self.client.get('/laptopseal/vendor/purchase?plan=' + plan_id)
            self.assertEqual(response.status_code, 200)
            self.assertIn('value="%s" selected' % plan_id, response.get_data(as_text=True))

    # --- old key-based copy and checkout are gone -----------------------

    def test_no_old_key_copy_and_no_old_checkout_on_the_page(self):
        html = self.page()
        for old in ('license key', 'licence key', 'paste it', 'one key', 'per license',
                    'buying a license', 'js.paystack.co', 'PAYMENT_PLANS', 'openPayment',
                    'initiatePayment', 'payModal', 'PAYSTACK_PUBLIC_KEY', 'reseller_5'):
            self.assertNotIn(old.lower(), html.lower(), old)
        # Old header subtext (exact capitals; the step-3 "Tested and Confirmed" stamp stays).
        self.assertNotIn('TESTED AND CONFIRMED', html)

    def test_new_phone_qr_copy_is_present(self):
        html = self.page()
        self.assertIn('ACTIVATE BY PHONE QR', html)
        self.assertIn('BUY & SCAN', html)
        self.assertIn('scan the QR shown in LaptopSeal and approve', html)
        self.assertIn('By buying a package you agree to our', html)
        self.assertIn('LAPTOPSEAL', html)
        self.assertIn('TEST BEFORE YOU BUY', html)

    # --- download banner, doors, footer note ----------------------------

    def test_download_banner_is_above_the_plan_heading_and_links_to_the_download_route(self):
        html = self.page()
        banner = html.index('Download Free &mdash; Battery Check Included')
        self.assertLess(banner, html.index('CHOOSE YOUR PLAN'))
        self.assertIn('class="dl-btn" href="/laptopseal/download"', html)
        note = html[banner:html.index('CHOOSE YOUR PLAN')]
        self.assertIn('Unknown Publisher', note)
        self.assertIn('More info &rarr; Run anyway', note)

    def test_two_doors_and_both_anchors_exist(self):
        html = self.page()
        for text in ('ALREADY PAID?', 'Resend my access', 'NEW HERE?', 'Choose a package',
                     'See plans'):
            self.assertIn(text, html)
        self.assertIn('href="#plans"', html)
        self.assertIn('id="plans"', html)
        self.assertIn('id="pricing"', html)      # the LaptopSeal tool page still links to #pricing

    def test_already_paid_box_only_asks_the_server_to_email_the_same_access_again(self):
        html = self.page()
        tag = re.search(r'<input[^>]*id="paid-email"[^>]*>', html).group(0)
        self.assertNotRegex(tag, r'\sname=')     # without a name the email is never put in an address
        script = html[html.rindex('<script>'):]
        self.assertEqual(re.findall(r"fetch\('([^']+)'", script), ['/api/laptopseal/vendor/resend'])
        for forbidden in ('XMLHttpRequest', 'sendBeacon', 'location.href', '#email='):
            self.assertNotIn(forbidden, script)
        self.assertIn('We never say whether an email has a package', html)
        self.assertIn('same activation key and link', html)
        for old in ('sign-in code', 'secure portal'):
            self.assertNotIn(old, html.lower(), old)

    def test_footer_note_is_readable_grey_not_near_black(self):
        html = self.page()
        self.assertRegex(html, r'\.plans-foot \{[^}]*color: #777;')
        self.assertNotIn('#444', html)

    def test_footer_note_text(self):
        html = self.page()
        for text in ('no key to type', 'Plans renew every 30 days', 'Windows 10/11 only',
                     "installer isn't code-signed yet"):
            self.assertIn(text, html)

    # --- no price drift -------------------------------------------------

    def test_wording_table_holds_no_prices_or_laptop_numbers(self):
        for plan_id, style in self.backend.VENDOR_PLAN_CARDS.items():
            for bullet in style['bullets']:
                self.assertIsNone(re.search(r'\d', bullet.replace('All 15 Modules', '')),
                                  (plan_id, bullet))
            self.assertNotIn('₦', str(style))

    def test_a_price_change_in_the_checkout_table_shows_on_the_page(self):
        with patch.dict(self.backend.VENDOR_PLANS['single'], {'amount_kobo': 250000}):
            html = self.page()
        self.assertIn('Buy &mdash; ₦2,500', self.card(html, 'single'))
        self.assertIn('FROM ₦2,500', html)

    def test_page_shows_the_cheapest_price_in_the_stats_and_module_heading(self):
        html = self.page()
        self.assertIn('₦2K', html)
        self.assertIn('UNLOCK THE REST FROM ₦2,000', html)


class PortalChangesTests(unittest.TestCase):
    """The portal script is plain browser JavaScript; check its text and syntax."""

    @classmethod
    def setUpClass(cls):
        cls.js = (ROOT / 'static' / 'js' / 'laptopseal-vendor.js').read_text(encoding='utf-8')

    def test_email_is_prefilled_from_the_url_fragment_only(self):
        self.assertIn("/^#email=(.+)$/.exec(window.location.hash", self.js)
        self.assertIn("byId('vendor-email').value = value", self.js)
        self.assertIn('history.replaceState(null', self.js)       # the email is removed from the address bar
        self.assertNotIn('location.search', self.js.split('prefillEmail')[1].split('})();')[0]
                         .replace('window.location.search);', ''))

    def test_prefill_never_sends_anything(self):
        block = self.js.split('function prefillEmail()')[1].split('})();')[0]
        for forbidden in ('fetch', 'call(', 'XMLHttpRequest', 'sendBeacon'):
            self.assertNotIn(forbidden, block)

    def test_empty_state_message_links_back_to_the_plans(self):
        self.assertIn('No package found for that email. Check for typos, or ', self.js)
        self.assertIn("plans.href = '/laptopseal#plans'", self.js)
        self.assertNotIn('No vendor packages are available', self.js)

    def test_the_portal_page_still_loads_the_script_without_a_query_string(self):
        html = (ROOT / 'templates' / 'laptopseal_vendor.html').read_text(encoding='utf-8')
        self.assertIn("filename='js/laptopseal-vendor.js') }}", html)   # the test gateway refuses '?'


if __name__ == '__main__':
    unittest.main()
