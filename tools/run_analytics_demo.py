"""Run the REAL website on this computer with a throwaway, in-memory database, to watch the Site Activity
counter work before it goes live. Nothing here touches the live site, the live database or any real key.

    python tools/run_analytics_demo.py            start it on http://127.0.0.1:5070
    python tools/run_analytics_demo.py --seed     the same, with a little made-up history already in it

Then:
  * Open  http://127.0.0.1:5070/laptopseal   in a PRIVATE / incognito window (or another browser) and click around:
    the price buttons, the Download button, the WhatsApp / TikTok links on the home page.
    Try a tagged address too, like  http://127.0.0.1:5070/laptopseal?utm_source=broadcast&utm_medium=whatsapp&utm_campaign=vendor_demo
  * In your normal window open  http://127.0.0.1:5070/victor-admin  and sign in with the demo password below,
    then click  "Site Activity (live)"  in the sidebar and watch the numbers change.

Your own clicks are NOT counted while you are signed in to the admin in that same browser: that is on purpose,
which is why the visitor window should be a different browser or a private window.
Everything disappears when you close this program (press Ctrl+C).
"""
import argparse
import datetime as dt
import os
import sys
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
DEMO_PASSWORD = 'demo-password'


def main(argv=None):
    parser = argparse.ArgumentParser(description='Watch the Site Activity counter work on a throwaway copy of the website.')
    parser.add_argument('--port', type=int, default=5070)
    parser.add_argument('--seed', action='store_true', help='start with a little made-up history')
    args = parser.parse_args(argv)

    import mongomock
    from cryptography.fernet import Fernet
    from werkzeug.security import generate_password_hash

    environment = {
        'MONGO_URI': 'mongodb://127.0.0.1:1/in-memory-demo', 'MONGO_DB_NAME': 'laptopseal_test', 'LAPTOPSEAL_TEST_MODE': '1',
        'FLASK_SECRET_KEY': 'demo-only-secret-key', 'ADMIN_PASSWORD_HASH': generate_password_hash(DEMO_PASSWORD),
        'LAPTOPSEAL_VENDOR_PAYMENTS_ENABLED': '1', 'LAPTOPSEAL_PAYMENTS_ENABLED': '0',
        'PAYSTACK_PUBLIC_KEY': 'pk_test_demo_only', 'PAYSTACK_SECRET_KEY': 'sk_test_demo_only',
        'LAPTOPSEAL_LICENSE_PEPPER': 'demo-only-pepper-long-enough', 'LAPTOPSEAL_DELIVERY_KEY': Fernet.generate_key().decode(),
    }
    os.environ.update(environment)                                   # for the whole run: the site reads these on every request
    with patch('pymongo.MongoClient', return_value=mongomock.MongoClient()):
        import app as website
    website.app.config['SESSION_COOKIE_SECURE'] = False          # plain http on this computer only

    if args.seed:
        import site_analytics
        db = website.get_db()
        site_analytics.ensure_indexes(db)
        now = dt.datetime.utcnow()
        sample = [('visit', '', 'broadcast', 'whatsapp', 'vendor_demo', '')] * 9 + [('visit', '', '', '', '', 'www.tiktok.com')] * 5 + \
                 [('visit', '', '', '', '', '')] * 4 + [('plan_click', 'basic', 'broadcast', 'whatsapp', 'vendor_demo', '')] * 4 + \
                 [('plan_click', 'single', '', '', '', 'www.tiktok.com')] * 2 + [('plan_click', 'unlimited', 'broadcast', 'whatsapp', 'vendor_demo', '')] * 2 + \
                 [('download_click', 'laptopseal', 'broadcast', 'whatsapp', 'vendor_demo', '')] * 3 + [('link_click', 'whatsapp', '', '', '', '')] * 2
        for number, (event, key, source, medium, campaign, ref) in enumerate(sample):
            site_analytics.record_event(db, {'event': event, 'key': key, 'page': '/laptopseal', 'utm_source': source,
                                             'utm_medium': medium, 'utm_campaign': campaign, 'ref': ref},
                                        now - dt.timedelta(minutes=2 * number))
        print('Seeded %d made-up events.' % len(sample))

    print('=' * 72)
    print(' SITE ACTIVITY DEMO  (a throwaway copy of the website, nothing here is live)')
    print(' Visitor view : http://127.0.0.1:%d/laptopseal   (use a private/incognito window)' % args.port)
    print(' Admin view   : http://127.0.0.1:%d/victor-admin  password: %s' % (args.port, DEMO_PASSWORD))
    print('                then click "Site Activity (live)" in the sidebar')
    print(' Press Ctrl+C to stop. Everything is forgotten when you do.')
    print('=' * 72)
    website.app.run(host='127.0.0.1', port=args.port, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
