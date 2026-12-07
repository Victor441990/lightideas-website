// The admin dashboard's live "Site Activity" page: its real script on a fake page with canned answers. No network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'templates', 'admin_dashboard.html'), 'utf8');
const start = html.indexOf("let siteRange = 'today';");
const end = html.indexOf('async function loadLinkStats() {');
assert(start >= 0 && end > start, 'site activity script not found');
const script = html.slice(start, end);
const flush = async () => { for (let i = 0; i < 8; i += 1) await new Promise(r => setImmediate(r)); };

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this._text = ''; this.style = {}; this.classes = new Set(); this.classList = { contains: c => this.classes.has(c) }; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(' '); }
  rows() { const found = []; (function walk(n) { if (n.tag === 'tr') found.push(n); n.children.forEach(walk); }(this)); return found; }
}

const NOW = '2026-12-08T14:30:00Z';
const canned = overrides => ({
  range: 'today', range_label: 'Today', since: '2026-12-07T23:00:00Z', generated_at: NOW,
  visits: {count: 42, today: 42}, download: {clicks: 9, today: 9}, plan_clicks_total: 14,
  plans: [{id: 'single', label: 'Single', price_naira: 2000, clicks: 2, today: 2}, {id: 'basic', label: 'Basic', price_naira: 8000, clicks: 6, today: 6},
          {id: 'business', label: 'Business', price_naira: 30000, clicks: 1, today: 1}, {id: 'unlimited', label: 'Unlimited', price_naira: 60000, clicks: 5, today: 5}],
  links: [{key: 'whatsapp', label: 'WhatsApp community', clicks: 4, where: 'links page'}, {key: 'out:www.tiktok.com', label: 'out:www.tiktok.com', clicks: 2, where: 'site'}],
  sources: [{source: 'broadcast / whatsapp / vendor_demo', visits: 30, plan_clicks: 11, download_clicks: 7, link_clicks: 1}, {source: 'direct', visits: 12, plan_clicks: 3, download_clicks: 2, link_clicks: 5}],
  daily: [{day: '2026-12-02', visits: 0, plan_clicks: 0, download_clicks: 0}, {day: '2026-12-08', visits: 42, plan_clicks: 14, download_clicks: 9}],
  recent: [{at: '2026-12-08T14:29:50Z', event: 'plan_click', key: 'unlimited', source: 'broadcast / whatsapp / vendor_demo', page: '/laptopseal'},
           {at: '2026-12-08T14:29:00Z', event: 'download_click', key: 'laptopseal', source: 'direct', page: '/'},
           {at: '2026-12-08T14:28:00Z', event: 'link_click', key: 'whatsapp', source: 'direct', page: '/catalog'},
           {at: '2026-12-08T14:27:00Z', event: 'link_click', key: 'out:www.tiktok.com', source: 'direct', page: '/'},
           {at: '2026-12-08T14:26:00Z', event: 'visit', key: '', source: 'direct', page: '/'}], ...overrides,
});

function open({replies = [canned()], active = true} = {}) {
  const nodes = {};
  const requests = [];
  const timers = new Map();
  let cleared = 0, nextTimer = 1, call = 0;
  const document = {
    getElementById: id => (nodes[id] ||= new Node('div')),
    createElement: tag => new Node(tag),
  };
  const page = document.getElementById('page-siteactivity');
  if (active) page.classes.add('active');
  const context = vm.createContext({
    document, console, Date, Number, String, Promise, encodeURIComponent, Error,
    setInterval: (fn, ms) => { timers.set(nextTimer, {fn, ms}); return nextTimer++; },
    clearInterval: id => { cleared += 1; timers.delete(id); },
    fetch: async (url, options) => {
      requests.push(url);
      const reply = replies[Math.min(call, replies.length - 1)];
      call += 1;
      if (reply instanceof Error) throw reply;
      if (reply.status) return {ok: false, status: reply.status, json: async () => ({})};
      return {ok: true, json: async () => reply};
    },
  });
  vm.runInContext(script + '\nthis.__api = {startSiteActivity, setSiteRange, loadSiteActivity, renderSiteActivity, saEventName, get siteTimer() { return siteTimer; }};', context);
  return {context, nodes, requests, timers, page, api: context.__api, cleared: () => cleared, tick: async () => { for (const t of [...timers.values()]) await t.fn(); await flush(); }};
}

const text = t => t.nodes.saContent.textContent;

test('opening the page loads the numbers at once and then every 4 seconds, with only one timer', async () => {
  const t = open();
  t.api.startSiteActivity();
  await flush();
  assert.equal(t.requests.length, 1);
  assert.equal(t.requests[0], '/api/site-activity/summary?range=today');
  assert.deepEqual([...t.timers.values()].map(x => x.ms), [4000]);
  t.api.startSiteActivity();                                                    // clicking the sidebar again
  assert.equal(t.timers.size, 1);
  await t.tick();
  assert.equal(t.requests.length, 3);
});

test('the cards, each price button with its price, sources, links, days and the live feed are all shown', async () => {
  const t = open();
  t.api.startSiteActivity();
  await flush();
  const all = text(t);
  for (const expected of ['Visits', '42', 'LaptopSeal download clicks', 'Price button clicks', '14',
                          'Single ₦2,000', 'Basic ₦8,000', 'Business ₦30,000', 'Unlimited ₦60,000',
                          'broadcast / whatsapp / vendor_demo', 'WhatsApp community', 'links page', 'out:www.tiktok.com',
                          '2026-12-08', 'Live feed (newest first)'])
    assert.ok(all.includes(expected), expected + ' missing from: ' + all.slice(0, 400));
  const plans = t.nodes.saContent.rows().filter(r => /^(Single|Basic|Business|Unlimited)/.test(r.textContent.trim()));
  assert.deepEqual(plans.map(r => r.children.map(c => c.textContent)),
    [['Single ₦2,000', '2', '2'], ['Basic ₦8,000', '6', '6'], ['Business ₦30,000', '1', '1'], ['Unlimited ₦60,000', '5', '5']]);
  assert.match(t.nodes.saUpdated.textContent, /^updated \d\d:\d\d:\d\d$/);
  assert.equal(t.nodes.saLive.textContent, '● LIVE');
});

test('the feed names each event in words and shows Lagos time (one hour ahead of the server clock)', async () => {
  const t = open();
  t.api.startSiteActivity();
  await flush();
  const feed = t.nodes.saContent.rows().map(r => r.textContent);
  const line = feed.find(l => l.includes('Price button: Unlimited'));
  assert.ok(line.includes('Price button: Unlimited (₦60,000) on /laptopseal'), line);
  assert.ok(line.includes('15:29:50'), line);                                   // 14:29:50 UTC is 15:29:50 in Lagos
  assert.ok(feed.some(l => l.includes('LaptopSeal download click on /')));
  assert.ok(feed.some(l => l.includes('WhatsApp link on /catalog')));
  assert.ok(feed.some(l => l.includes('Link to www.tiktok.com')));
  assert.ok(feed.some(l => l.startsWith('Visit on /')));
});

test('switching the range asks for that range and highlights its button', async () => {
  const t = open({replies: [canned(), canned({range: '7d', range_label: 'Last 7 days'})]});
  t.api.startSiteActivity();
  await flush();
  t.api.setSiteRange('7d');
  await flush();
  assert.equal(t.requests.pop(), '/api/site-activity/summary?range=7d');
  assert.equal(t.nodes['saRange-7d'].style.opacity, '1');
  assert.equal(t.nodes['saRange-today'].style.opacity, '0.45');
  assert.match(text(t), /Last 7 days/);
});

test('it stops refreshing the moment you leave the page', async () => {
  const t = open();
  t.api.startSiteActivity();
  await flush();
  t.page.classes.delete('active');                                              // you clicked another sidebar item
  const before = t.requests.length;
  await t.tick();
  assert.equal(t.requests.length, before);                                      // no request was made
  assert.equal(t.timers.size, 0);
  assert.equal(t.cleared(), 1);
});

test('a failed refresh says so, keeps the last numbers on screen, and recovers by itself', async () => {
  const t = open({replies: [canned(), new Error('offline'), {status: 500}, canned({visits: {count: 77, today: 77}})]});
  t.api.startSiteActivity();
  await flush();
  assert.match(text(t), /42/);
  await t.tick();                                                               // network down
  assert.match(t.nodes.saError.textContent, /Could not refresh just now \(offline\)/);
  assert.equal(t.nodes.saError.style.display, 'block');
  assert.equal(t.nodes.saLive.textContent, '○ reconnecting');
  assert.match(text(t), /42/);                                                  // the last good numbers are still there
  await t.tick();                                                               // server error
  assert.match(t.nodes.saError.textContent, /HTTP 500/);
  await t.tick();                                                               // back
  assert.equal(t.nodes.saError.style.display, 'none');
  assert.equal(t.nodes.saLive.textContent, '● LIVE');
  assert.match(text(t), /77/);
});

test('a quiet site shows friendly empty messages instead of blank boxes', async () => {
  const t = open({replies: [canned({visits: {count: 0, today: 0}, download: {clicks: 0, today: 0}, plan_clicks_total: 0, sources: [], links: [], recent: [],
                                    plans: canned().plans.map(p => ({...p, clicks: 0, today: 0}))})]});
  t.api.startSiteActivity();
  await flush();
  const all = text(t);
  assert.ok(all.includes('Nothing yet. Tag a link with ?utm_source=... and share it.'));
  assert.ok(all.includes('No link clicks yet.'));
  assert.ok(all.includes('Waiting for the first visit...'));
  assert.ok(all.includes('Single ₦2,000'));                                     // the four price buttons always show, even at zero
});

test('whatever text arrives is shown as plain text, never as page code', async () => {
  const nasty = '<img src=x onerror=alert(1)>';
  const t = open({replies: [canned({sources: [{source: nasty, visits: 1, plan_clicks: 0, download_clicks: 0, link_clicks: 0}],
                                    recent: [{at: NOW, event: 'link_click', key: 'out:' + nasty, source: nasty, page: '/' + nasty}]})]});
  t.api.startSiteActivity();
  await flush();
  assert.ok(text(t).includes(nasty));
  assert.doesNotMatch(script, /innerHTML/);
});

test('the sidebar and the page are wired up in the real dashboard', () => {
  assert.match(html, /showPage\('siteactivity'\);startSiteActivity\(\)/);
  assert.match(html, /id="page-siteactivity"/);
  for (const key of ['today', '7d', '30d', 'all']) assert.ok(html.includes("setSiteRange('" + key + "')"), key);
});
