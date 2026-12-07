"""Our own, private site activity counter. No Google, no third party, no cookies.

It counts four things that matter for selling LaptopSeal:
  visit           someone arrived on the site (once per browser session), and where from
  plan_click      one of the four price buttons was clicked (single / basic / business / unlimited)
  download_click  the LaptopSeal download link was clicked (counted before the redirect to GitHub)
  link_click      any other link that matters: WhatsApp, phone, email, links to other websites

What is stored for each event: the time, the event, a short key (for example "basic"), the page PATH
(never a query string or fragment, so a secret in an address can never be saved), and where the
visitor came from (utm_source / utm_medium / utm_campaign from a tagged link, or the referring website's
name). What is NEVER stored: the visitor's IP address, browser details, a cookie, an email address, or
anything typed into a form.

Everything here is plain functions on a database object, so it is easy to test without a web server.
"""
import datetime as dt
import hashlib
import re
from urllib.parse import urlsplit

from laptopseal_vendor import VENDOR_PLANS

EVENTS = ('visit', 'plan_click', 'download_click', 'link_click')
PLAN_LABELS = {'single': 'Single', 'basic': 'Basic', 'business': 'Business', 'unlimited': 'Unlimited'}
LEGACY_LINK_LABELS = {'website': 'Our website', 'whatsapp': 'WhatsApp community', 'telegram': 'Telegram channel',
                      'diagnostic': 'Diagnostic tool (links page)'}
LAGOS_OFFSET = dt.timedelta(hours=1)               # West Africa Time: UTC+1, no daylight saving
RANGES = {'today': 'Today', '7d': 'Last 7 days', '30d': 'Last 30 days', 'all': 'All time'}
RETENTION_DAYS = 400
RECENT_LIMIT = 25
RATE_LIMIT = 3000                                   # events per sender per hour; far more than any real visitor
RATE_WINDOW = dt.timedelta(hours=1)
SOURCE_LIMIT = 20

_KEY = re.compile(r'^[a-z0-9][a-z0-9_.:/-]{0,79}$')        # no @: an email address can never be a key
_TAG = re.compile(r'^[a-z0-9][a-z0-9_.+-]{0,39}$')
_HOST = re.compile(r'^[a-z0-9]([a-z0-9.-]{0,98}[a-z0-9])?$')
_PATH = re.compile(r'^/[A-Za-z0-9/_.-]{0,99}$')
BOT = re.compile(r'bot|crawl|spider|slurp|preview|facebookexternalhit|headless|lighthouse|monitor|curl|wget|'
                 r'python-requests|httpclient', re.I)


# --- accepting an event -----------------------------------------------------------------------------

def _text(value):
    return value.strip().lower()[:100] if isinstance(value, str) else ''


def _path(value):
    """The page path only: anything after ? or # is thrown away, so a token in an address is never kept."""
    if not isinstance(value, str):
        return ''
    cut = re.split(r'[?#]', value.strip(), maxsplit=1)[0]
    return cut if _PATH.match(cut) else ''


def _tag(value):
    text = _text(value)
    return text if _TAG.match(text) else ''


def _host(value, own_host=''):
    """A referring website's name (never a full address). Our own site is not a referrer."""
    if isinstance(value, str) and len(value.strip()) > 100:
        return ''
    text = _text(value)
    if not text:
        return ''
    if '//' in text:
        text = (urlsplit(text).hostname or '')
    text = text.split('/')[0].split(':')[0].strip('.')
    own = (own_host or '').lower().split(':')[0]
    strip = lambda h: h[4:] if h.startswith('www.') else h
    if not text or strip(text) == strip(own) or not _HOST.match(text):
        return ''
    return text


def clean_event(payload, own_host=''):
    """A safe event record, or None if it is not one of ours. Unknown fields are ignored."""
    if not isinstance(payload, dict):
        return None
    event = payload.get('event')
    if event not in EVENTS:
        return None
    key = _text(payload.get('key'))
    if event == 'visit':
        key = ''
    elif event == 'plan_click':
        if key not in VENDOR_PLANS:
            return None
    elif event == 'download_click':
        if key != 'laptopseal':
            return None
    elif not _KEY.match(key):
        return None
    return {'event': event, 'key': key, 'page': _path(payload.get('page')),
            'utm_source': _tag(payload.get('utm_source')), 'utm_medium': _tag(payload.get('utm_medium')),
            'utm_campaign': _tag(payload.get('utm_campaign')), 'ref': _host(payload.get('ref'), own_host)}


def ensure_indexes(db):
    """Fast lookups and automatic clean-up of events older than RETENTION_DAYS. Safe to call again."""
    db.site_events.create_index('ts', name='site_events_ttl', expireAfterSeconds=RETENTION_DAYS * 86400)
    db.site_events.create_index([('event', 1), ('key', 1), ('ts', -1)], name='site_events_by_event')
    db.site_rate_limits.create_index('expires_at', name='site_rate_limits_ttl', expireAfterSeconds=0)


def allow(db, sender, salt, now=None, limit=None):
    """Stops one sender flooding the counter. Self-contained on purpose: it needs no other setting, so a
    missing licence setting can never make the counter silently record nothing. The sender is kept only as
    a one-way hash, for at most an hour, in a separate collection; it is never stored with an event."""
    now = now or dt.datetime.utcnow()
    limit = limit or RATE_LIMIT
    key = hashlib.sha256(('site-analytics|' + str(salt) + '|' + str(sender)).encode('utf-8')).hexdigest()[:32]
    active = db.site_rate_limits.find_one_and_update(
        {'_id': key, 'expires_at': {'$gt': now}}, {'$inc': {'count': 1}}, return_document=True)
    if active is None:
        db.site_rate_limits.replace_one({'_id': key}, {'_id': key, 'count': 1, 'expires_at': now + RATE_WINDOW}, upsert=True)
        return True
    return active['count'] <= limit


def record_event(db, event, now=None):
    document = dict(event, ts=now or dt.datetime.utcnow())
    db.site_events.insert_one(document)
    return document


# --- reading it back ---------------------------------------------------------------------------------

def source_label(doc):
    """Where a visitor came from, in words: a tagged link, a referring site, or direct."""
    tagged = [doc.get(k) for k in ('utm_source', 'utm_medium', 'utm_campaign') if doc.get(k)]
    if tagged:
        return ' / '.join(tagged)
    return doc.get('ref') or 'direct'


def range_start(now, key):
    """The start of the range in UTC. Days are Lagos days (a day starts at midnight in Lagos)."""
    if key == 'all':
        return None
    local = now + LAGOS_OFFSET
    start_today = local.replace(hour=0, minute=0, second=0, microsecond=0) - LAGOS_OFFSET
    return start_today - dt.timedelta(days={'today': 0, '7d': 6, '30d': 29}[key])


def _counts(db, since):
    match = {'ts': {'$gte': since}} if since else {}
    rows = db.site_events.aggregate([{'$match': match},
                                     {'$group': {'_id': {'e': '$event', 'k': '$key'}, 'n': {'$sum': 1}}}])
    return {(row['_id']['e'], row['_id']['k']): row['n'] for row in rows}


def _legacy_link_counts(db, since):
    query = {'ts': {'$gte': since.isoformat()}} if since else {}
    counts = {}
    for row in db.click_log.find(query, {'link': 1}):
        counts[row.get('link') or 'unknown'] = counts.get(row.get('link') or 'unknown', 0) + 1
    return counts


def summarize(db, now=None, range_key='today'):
    """Everything the admin Site Activity page shows. `now` is a naive UTC time."""
    if range_key not in RANGES:
        range_key = 'today'
    now = now or dt.datetime.utcnow()
    since = range_start(now, range_key)
    in_range = _counts(db, since)
    today = _counts(db, range_start(now, 'today'))

    plans = [{'id': plan_id, 'label': PLAN_LABELS.get(plan_id, plan_id.title()),
              'price_naira': plan['amount_kobo'] // 100,
              'clicks': in_range.get(('plan_click', plan_id), 0), 'today': today.get(('plan_click', plan_id), 0)}
             for plan_id, plan in VENDOR_PLANS.items()]

    links = {}
    for (event, key), n in in_range.items():
        if event == 'link_click':
            links[key] = {'key': key, 'label': key, 'clicks': n, 'where': 'site'}
    for key, n in _legacy_link_counts(db, since).items():
        row = links.setdefault('links-page:' + key, {'key': key, 'label': LEGACY_LINK_LABELS.get(key, key),
                                                     'clicks': 0, 'where': 'links page'})
        row['clicks'] += n
    link_rows = sorted(links.values(), key=lambda r: (-r['clicks'], r['label']))

    sources = {}
    match = {'ts': {'$gte': since}} if since else {}
    for row in db.site_events.aggregate([
            {'$match': match},
            {'$group': {'_id': {'s': '$utm_source', 'm': '$utm_medium', 'c': '$utm_campaign', 'r': '$ref', 'e': '$event'},
                        'n': {'$sum': 1}}}]):
        ident = row['_id']
        label = source_label({'utm_source': ident.get('s'), 'utm_medium': ident.get('m'),
                              'utm_campaign': ident.get('c'), 'ref': ident.get('r')})
        entry = sources.setdefault(label, {'source': label, 'visits': 0, 'plan_clicks': 0,
                                           'download_clicks': 0, 'link_clicks': 0})
        entry[{'visit': 'visits', 'plan_click': 'plan_clicks', 'download_click': 'download_clicks',
               'link_click': 'link_clicks'}[ident['e']]] += row['n']
    source_rows = sorted(sources.values(), key=lambda r: (-(r['visits'] + r['plan_clicks'] + r['download_clicks']
                                                            + r['link_clicks']), r['source']))[:SOURCE_LIMIT]

    daily = _daily(db, now)
    recent = [{'at': doc['ts'].isoformat() + 'Z', 'event': doc['event'], 'key': doc.get('key', ''),
               'source': source_label(doc), 'page': doc.get('page', '')}
              for doc in db.site_events.find({}).sort('ts', -1).limit(RECENT_LIMIT)]

    return {'range': range_key, 'range_label': RANGES[range_key], 'since': since.isoformat() + 'Z' if since else None,
            'generated_at': now.isoformat() + 'Z',
            'visits': {'count': in_range.get(('visit', ''), 0), 'today': today.get(('visit', ''), 0)},
            'plans': plans,
            'plan_clicks_total': sum(p['clicks'] for p in plans),
            'download': {'clicks': in_range.get(('download_click', 'laptopseal'), 0),
                         'today': today.get(('download_click', 'laptopseal'), 0)},
            'links': link_rows, 'sources': source_rows, 'daily': daily, 'recent': recent}


def _daily(db, now):
    """The last 7 Lagos days (oldest first) with visits, plan clicks and downloads for each."""
    first = range_start(now, '7d')
    days = {}
    for offset in range(7):
        label = (first + LAGOS_OFFSET + dt.timedelta(days=offset)).strftime('%Y-%m-%d')
        days[label] = {'day': label, 'visits': 0, 'plan_clicks': 0, 'download_clicks': 0}
    for doc in db.site_events.find({'ts': {'$gte': first}, 'event': {'$in': ['visit', 'plan_click', 'download_click']}},
                                   {'ts': 1, 'event': 1}).limit(50000):
        label = (doc['ts'] + LAGOS_OFFSET).strftime('%Y-%m-%d')
        if label in days:
            days[label][{'visit': 'visits', 'plan_click': 'plan_clicks', 'download_click': 'download_clicks'}[doc['event']]] += 1
    return list(days.values())
