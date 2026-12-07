// static/js/site-activity.js in a fake browser: what it sends, when, and that it never breaks a page.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'js', 'site-activity.js'), 'utf8');

class FakeBlob { constructor(parts, options) { this.text = parts.join(''); this.type = options && options.type; } }

function makeStore(blocked) {
  const map = new Map();
  return blocked ? null : { map, getItem: k => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, String(v)), removeItem: k => map.delete(k) };
}

// A fake page. `session`/`local` can be passed in to simulate moving on to a second page in the same browser.
function page({ url = 'https://lightideastechnology.com.ng/laptopseal', referrer = '', session, local, beacon = 'ok', dnt = null, blockStorage = false } = {}) {
  const location = new URL(url);
  const sent = { beacons: [], fetches: [] };
  const handlers = {};
  const document = {
    referrer,
    addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
    createElement() {
      return { set href(value) { const u = new URL(value, url); this._u = u; this.hostname = u.hostname; }, get href() { return this._u.href; } };
    },
  };
  const sessionStore = session || makeStore(false);
  const localStore = local || makeStore(false);
  const window = {};
  if (blockStorage) {
    Object.defineProperty(window, 'sessionStorage', { get() { throw new Error('blocked'); } });
    Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } });
  } else {
    window.sessionStorage = sessionStore;
    window.localStorage = localStore;
  }
  const navigator = { doNotTrack: dnt };
  if (beacon !== 'missing') navigator.sendBeacon = (target, blob) => { sent.beacons.push({ target, blob }); return beacon === 'ok'; };
  const context = vm.createContext({
    window, document, navigator, location, Blob: FakeBlob, JSON, String, decodeURIComponent, console,
    fetch: (target, options) => { sent.fetches.push({ target, options }); return Promise.resolve(); },
  });
  vm.runInContext(source, context);
  const events = () => sent.beacons.map(b => JSON.parse(b.blob.text));
  const link = (href, attrs = {}) => {
    const u = new URL(href, url);
    return { tagName: 'A', href: u.href, hostname: u.hostname, pathname: u.pathname, search: u.search, protocol: u.protocol,
             getAttribute: name => (name in attrs ? attrs[name] : null), parentNode: document };
  };
  const click = (target, type = 'click', button = 0) => (handlers[type] || []).forEach(fn => fn({ type, target, button }));
  return { sent, events, link, click, handlers, sessionStore, localStore, document };
}

test('the first page of a session records one visit; moving to a second page records none', () => {
  const first = page({ url: 'https://lightideastechnology.com.ng/' });
  assert.deepEqual(first.events().map(e => e.event), ['visit']);
  assert.equal(first.events()[0].page, '/');
  const second = page({ url: 'https://lightideastechnology.com.ng/laptopseal', session: first.sessionStore });
  assert.deepEqual(second.events(), []);
  assert.equal(first.sent.beacons[0].target, '/api/site-activity/event');
  assert.equal(first.sent.beacons[0].blob.type, 'application/json');
});

test('a tagged link is recorded as the source, and it wins over the referrer', () => {
  const p = page({ url: 'https://lightideastechnology.com.ng/laptopseal?utm_source=Broadcast&utm_medium=whatsapp&utm_campaign=vendor_demo',
                   referrer: 'https://l.facebook.com/l.php?u=x' });
  const [visit] = p.events();
  assert.deepEqual([visit.utm_source, visit.utm_medium, visit.utm_campaign, visit.ref], ['Broadcast', 'whatsapp', 'vendor_demo', '']);
  assert.equal(visit.page, '/laptopseal');                                  // the path only, never the query string
  assert.doesNotMatch(p.sent.beacons[0].blob.text, /\?utm|l\.php/);
});

test('a visitor from another website is recorded by that site name only; our own site is not a source', () => {
  const tiktok = page({ referrer: 'https://www.tiktok.com/@somebody/video/123?secret=1' });
  assert.equal(tiktok.events()[0].ref, 'tiktok.com');
  assert.doesNotMatch(tiktok.sent.beacons[0].blob.text, /somebody|secret/);
  const ours = page({ referrer: 'https://lightideastechnology.com.ng/catalog' });
  assert.equal(ours.events()[0].ref, '');
  const direct = page({ referrer: '' });
  assert.equal(direct.events()[0].ref, '');
});

test('the source is remembered for the whole session, so a click later still knows the broadcast it came from', () => {
  const landing = page({ url: 'https://lightideastechnology.com.ng/?utm_source=broadcast&utm_campaign=vendor_demo' });
  const next = page({ url: 'https://lightideastechnology.com.ng/laptopseal', session: landing.sessionStore });
  next.click(next.link('/laptopseal/vendor/purchase?plan=basic'));
  const [click] = next.events();
  assert.deepEqual([click.event, click.key, click.utm_source, click.utm_campaign], ['plan_click', 'basic', 'broadcast', 'vendor_demo']);
});

test('a new tagged link in the same session replaces the remembered source', () => {
  const first = page({ url: 'https://lightideastechnology.com.ng/?utm_source=a' });
  const second = page({ url: 'https://lightideastechnology.com.ng/laptopseal?utm_source=b', session: first.sessionStore });
  second.click(second.link('/laptopseal/download'));
  assert.equal(second.events().pop().utm_source, 'b');
});

test('each price button is recorded with its own plan, by label and by address', () => {
  const p = page();
  p.click(p.link('/laptopseal/vendor/purchase?plan=single', { 'data-track-event': 'plan_click', 'data-track-key': 'single' }));
  for (const plan of ['basic', 'business', 'unlimited']) p.click(p.link('/laptopseal/vendor/purchase?plan=' + plan));   // no labels: found by the address
  assert.deepEqual(p.events().slice(1).map(e => [e.event, e.key]),
    [['plan_click', 'single'], ['plan_click', 'basic'], ['plan_click', 'business'], ['plan_click', 'unlimited']]);
});

test('a purchase link without a real plan is not counted', () => {
  const p = page();
  p.click(p.link('/laptopseal/vendor/purchase'));
  p.click(p.link('/laptopseal/vendor/purchase?plan=gold'));
  p.click(p.link('/laptopseal/vendor'));
  assert.deepEqual(p.events().map(e => e.event), ['visit']);
});

test('the download link is counted on the click, including a click on something inside it', () => {
  const p = page();
  const a = p.link('/laptopseal/download');
  p.click(a);
  const inner = { tagName: 'SPAN', parentNode: { tagName: 'DIV', parentNode: a } };       // an icon or text inside the button
  p.click(inner);
  assert.deepEqual(p.events().slice(1).map(e => [e.event, e.key]), [['download_click', 'laptopseal'], ['download_click', 'laptopseal']]);
});

test('WhatsApp, phone, email and other websites are counted by kind, never by address or number', () => {
  const p = page();
  p.click(p.link('https://wa.me/2348012345678?text=hello'));
  p.click(p.link('https://api.whatsapp.com/send?phone=234801'));
  p.click(p.link('tel:+2348012345678'));
  p.click(p.link('mailto:someone@example.com'));
  p.click(p.link('https://www.tiktok.com/@lightideas'));
  const keys = p.events().slice(1).map(e => e.key);
  assert.deepEqual(keys, ['whatsapp', 'whatsapp', 'phone', 'email', 'out:www.tiktok.com']);
  const all = p.sent.beacons.map(b => b.blob.text).join('');
  assert.doesNotMatch(all, /2348012345678|someone@example|@lightideas|hello/);
});

test('links inside our own site are ignored, and so are things that are not links', () => {
  const p = page();
  p.click(p.link('/catalog'));
  p.click(p.link('/guide#install'));
  p.click({ tagName: 'DIV', parentNode: p.document });
  p.click(null);
  p.click(undefined);
  assert.deepEqual(p.events().map(e => e.event), ['visit']);
});

test('the links page counts its own links, so only the plan and download clicks are added there', () => {
  const p = page({ url: 'https://lightideastechnology.com.ng/links' });
  p.click(p.link('https://wa.me/123'));
  p.click(p.link('tel:+234'));
  p.click(p.link('/laptopseal/download', { 'data-track-event': 'download_click', 'data-track-key': 'laptopseal' }));
  assert.deepEqual(p.events().map(e => e.event), ['visit', 'download_click']);
});

test('a middle click opens a link too and is counted; a right click is not', () => {
  const p = page();
  p.click(p.link('/laptopseal/download'), 'auxclick', 1);
  p.click(p.link('/laptopseal/download'), 'auxclick', 2);
  assert.equal(p.events().filter(e => e.event === 'download_click').length, 1);
});

test('the event goes by sendBeacon, and by fetch with keepalive when the browser has none or refuses', () => {
  const noBeacon = page({ beacon: 'missing' });
  assert.equal(noBeacon.sent.beacons.length, 0);
  assert.equal(noBeacon.sent.fetches.length, 1);
  assert.equal(noBeacon.sent.fetches[0].options.keepalive, true);
  assert.equal(noBeacon.sent.fetches[0].options.method, 'POST');
  assert.equal(JSON.parse(noBeacon.sent.fetches[0].options.body).event, 'visit');
  const refused = page({ beacon: 'refuse' });
  assert.equal(refused.sent.fetches.length, 1);                                // the beacon said no: fell back
});

test('?notrack=1 stops counting this browser for good, and ?notrack=0 starts again', () => {
  const local = makeStore(false);
  const off = page({ url: 'https://lightideastechnology.com.ng/?notrack=1', local });
  assert.deepEqual(off.events(), []);
  assert.equal(off.handlers.click, undefined);                                  // not even listening
  const later = page({ url: 'https://lightideastechnology.com.ng/laptopseal', local });
  later.click && later.click(later.link('/laptopseal/download'));
  assert.deepEqual(later.events(), []);
  const on = page({ url: 'https://lightideastechnology.com.ng/?notrack=0', local });
  assert.deepEqual(on.events().map(e => e.event), ['visit']);
});

test('Do Not Track is respected', () => {
  assert.deepEqual(page({ dnt: '1' }).events(), []);
  assert.equal(page({ dnt: '0' }).events().length, 1);
});

test('blocked storage never breaks the page: it still counts, and never throws', () => {
  const p = page({ blockStorage: true });
  assert.equal(p.events()[0].event, 'visit');
  assert.doesNotThrow(() => p.click(p.link('/laptopseal/download')));
  assert.equal(p.events().filter(e => e.event === 'download_click').length, 1);
});

test('a failure while sending never reaches the visitor', () => {
  const broken = page();
  assert.doesNotThrow(() => broken.click({ get tagName() { throw new Error('odd element'); } }));
  const throwingBeacon = page({ beacon: 'missing' });
  assert.ok(throwingBeacon.handlers.click.length > 0);
});

test('it is plain old-browser JavaScript and only ever talks to this website', () => {
  const code = source.replace(/\/\*[\s\S]*?\*\//g, '');                                       // look at the code, not the comments
  assert.doesNotMatch(code, /=>|\blet\b|\bconst\b|\?\.|\?\?|async |await |class /);              // no modern syntax
  assert.deepEqual([...source.matchAll(/ENDPOINT = '([^']+)'/g)].map(m => m[1]), ['/api/site-activity/event']);
  assert.doesNotMatch(source, /https?:\/\/|XMLHttpRequest|document\.cookie|localStorage\.setItem\([^)]*(email|name)/);
});
