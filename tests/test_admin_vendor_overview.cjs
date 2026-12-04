// The admin page's vendor packages section: the page's real script, a fake page, canned data. No network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const page = fs.readFileSync(path.join(__dirname, '..', 'templates', 'laptopseal_admin.html'), 'utf8');
const script = page.slice(page.lastIndexOf('<script>') + 8, page.lastIndexOf('</script>'));

class Node {
  constructor(tag) {
    this.tag = tag; this.children = []; this.parentNode = null; this._text = ''; this.className = '';
    this.style = {}; this.handlers = {}; this.value = ''; this.checked = false; this.innerHTMLWrites = 0;
  }
  appendChild(child) { child.parentNode = this; this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = []; nodes.forEach(node => this.appendChild(node)); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
  get firstChild() { return this.children[0]; }
  set innerHTML(value) { this.innerHTMLWrites += 1; this._text = String(value); }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  scrollIntoView() { this.scrolled = true; }
  rows() { const body = this.children.find(c => c.tag === 'table')?.children.find(c => c.tag === 'tbody'); return body ? body.children : []; }
}

const row = overrides => ({
  id: 'p-' + Math.random().toString(36).slice(2, 8), email: 'buyer@example.test', plan_id: 'basic', price_naira: 8000,
  source: 'paystack_verified', environment: 'production', state: 'active',
  issued_at: '2026-12-04T10:00:00Z', expires_at: '2027-01-03T10:00:00Z', days_left: 29,
  max_devices: 5, allocated_count: 2, key: 'tied', link: 'created', link_opened: 3,
  email_code: 'sent', email_label: 'Sent 2x', access_emailed_at: '2026-12-04T10:05:00Z', ...overrides,
});
const summary = {total: 4, live: 3, test: 1, active: 3, expired: 1, revoked: 0, slots_used: 3, slots_total: 11,
                 keys_unused: 1, keys_tied: 1, no_key_yet: 1, links_opened: 3, live_revenue_naira: 40000};

async function open({overview, overviewStatus = 200}) {
  const nodes = {};
  const requests = [];
  const document = {
    getElementById: id => (nodes[id] ||= new Node('div')),
    createElement: tag => new Node(tag),
    querySelector: () => ({content: 'csrf-token'}),
  };
  nodes.vpStatus = Object.assign(new Node('select'), {value: 'all'});
  nodes.vpLiveOnly = Object.assign(new Node('input'), {checked: true});
  const context = {
    document, location: {hash: ''}, console, Number, Date, JSON,
    window: {confirm: () => true},
    fetch: async (url, request = {}) => {
      requests.push(url);
      if (url.startsWith('/api/laptopseal/vendor-packages/overview'))
        return {ok: overviewStatus === 200, status: overviewStatus, json: async () => overview};
      if (url.startsWith('/laptopseal/admin_data'))
        return {ok: true, json: async () => ({licenses: [], total: 0, active: 0, expired: 0, revenue: 0})};
      if (url.startsWith('/api/laptopseal/vendor-packages?'))
        return {ok: true, json: async () => ({packages: []})};
      return {ok: true, json: async () => ({configured: false})};
    },
  };
  vm.runInNewContext(script, context);
  for (let i = 0; i < 10; i += 1) await new Promise(resolve => setImmediate(resolve));
  return {nodes, requests, context};
}

test('the totals boxes show packages, active, expired, laptops in use, unused keys and live revenue', async () => {
  const {nodes} = await open({overview: {summary, packages: [row({})]}});
  assert.equal(nodes['vs-packages'].textContent, '3');
  assert.equal(nodes['vs-active'].textContent, '3');
  assert.equal(nodes['vs-expired'].textContent, '1');
  assert.equal(nodes['vs-slots'].textContent, '3 / 11');
  assert.equal(nodes['vs-keys'].textContent, '1');
  assert.match(nodes['vs-revenue'].textContent, /^₦40,000$/);
});

test('each package row shows buyer, plan, price, laptops used, status, key, link and the email state', async () => {
  const {nodes} = await open({overview: {summary, packages: [row({})]}});
  const rows = nodes.vpTableWrap.rows();
  assert.equal(rows.length, 1);
  const text = rows[0].textContent;
  for (const expected of ['buyer@example.test', 'Basic', '₦8,000', '2 / 5', 'Active (29 d left)',
                          'In use on a laptop', 'Created (opened 3x)', 'Sent 2x', 'Manage'])
    assert.ok(text.includes(expected), expected + ' in: ' + text);
  assert.ok(nodes.vpTableWrap.children[0].children[0].textContent.includes('Key + link email'));
});

test('expired, revoked, unused-key and no-key rows each say so in plain words', async () => {
  const {nodes} = await open({overview: {summary, packages: [
    row({state: 'expired', days_left: 0, email: 'a@example.test'}),
    row({state: 'revoked', email: 'b@example.test'}),
    row({key: 'unused', link_opened: 0, email_code: 'not_emailed', email_label: 'Created, not emailed yet', email: 'c@example.test'}),
    row({key: 'none', link: 'none', email_code: 'old_email_only', email_label: 'Old email only, no key/link yet (use Resend)',
         email: 'd@example.test', access_emailed_at: null}),
  ]}});
  const [expired, revoked, unused, old] = nodes.vpTableWrap.rows().map(r => r.textContent);
  assert.ok(expired.includes('Expired'));
  assert.ok(revoked.includes('Revoked'));
  assert.ok(unused.includes('Created, not used yet') && unused.includes('Created, not emailed yet'));
  assert.ok(old.includes('None yet') && old.includes('use Resend'));
});

test('a full package is marked and a free owner package says free', async () => {
  const {nodes} = await open({overview: {summary, packages: [
    row({allocated_count: 5, email: 'full@example.test'}),
    row({source: 'owner_issued', price_naira: 0, plan_id: 'unlimited', email: 'owner@example.test'}),
  ]}});
  const [full, owner] = nodes.vpTableWrap.rows();
  assert.ok(full.textContent.includes('5 / 5'));
  assert.ok(owner.textContent.includes('free') && owner.textContent.includes('owner') && owner.textContent.includes('Unlimited'));
});

test('the filters work: by status, and live-only hides test packages', async () => {
  const {nodes, context} = await open({overview: {summary, packages: [
    row({email: 'live-active@example.test'}),
    row({state: 'expired', email: 'live-expired@example.test'}),
    row({environment: 'test', email: 'test-package@example.test'}),
  ]}});
  assert.equal(nodes.vpTableWrap.rows().length, 2);                    // live only by default
  assert.ok(!nodes.vpTableWrap.textContent.includes('test-package@example.test'));
  nodes.vpStatus.value = 'expired';
  context.renderVendorOverview();
  assert.equal(nodes.vpTableWrap.rows().length, 1);
  assert.ok(nodes.vpTableWrap.rows()[0].textContent.includes('live-expired@example.test'));
  nodes.vpStatus.value = 'all';
  nodes.vpLiveOnly.checked = false;
  context.renderVendorOverview();
  assert.equal(nodes.vpTableWrap.rows().length, 3);
  assert.ok(nodes.vpTableWrap.textContent.includes('test-package@example.test'));
  assert.match(nodes.vpOverviewNote.textContent, /3 of 3 package/);
});

test('buyer details are shown as plain text, never as page code', async () => {
  const nasty = '<img src=x onerror=alert(1)>@example.test';
  const {nodes} = await open({overview: {summary, packages: [row({email: nasty})]}});
  assert.ok(nodes.vpTableWrap.rows()[0].textContent.includes(nasty));    // literally those characters
  assert.equal(nodes.vpTableWrap.innerHTMLWrites, 0);
  assert.equal(nodes.vpTableWrap.children.every(child => child.tag !== 'img'), true);
});

test('Manage opens that package in the unbind tool below', async () => {
  const id = 'abcdef1234567890abcdef1234567890';
  const {nodes, requests} = await open({overview: {summary, packages: [row({id})]}});
  const manage = nodes.vpTableWrap.rows()[0].children[10].children[0];
  manage.handlers.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(nodes.vpQuery.value, id);
  assert.ok(requests.some(url => url.startsWith('/api/laptopseal/vendor-packages?q=' + id)));
  assert.equal(nodes.vpQuery.scrolled, true);
});

test('with no packages it says so, and a failed load says so instead of showing a blank', async () => {
  const empty = await open({overview: {summary: {...summary, live: 0, active: 0, expired: 0, slots_used: 0, slots_total: 0,
                                                 keys_unused: 0, no_key_yet: 0, live_revenue_naira: 0}, packages: []}});
  assert.match(empty.nodes.vpTableWrap.textContent, /No packages match/);
  assert.equal(empty.nodes['vs-revenue'].textContent, '₦0');
  const failed = await open({overview: {}, overviewStatus: 401});
  assert.match(failed.nodes.vpTableWrap.textContent, /Could not load vendor packages/);
});
