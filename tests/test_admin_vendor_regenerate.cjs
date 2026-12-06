// The admin page's "New key / New link" buttons: the page's real script, a fake page, canned answers. No network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const page = fs.readFileSync(path.join(__dirname, '..', 'templates', 'laptopseal_admin.html'), 'utf8');
const script = page.slice(page.lastIndexOf('<script>') + 8, page.lastIndexOf('</script>'));
const flush = async () => { for (let i = 0; i < 10; i += 1) await new Promise(r => setImmediate(r)); };

class Node {
  constructor(tag) { this.tag = tag; this.children = []; this._text = ''; this.style = {}; this.handlers = {}; this.value = ''; this.checked = false; this.className = ''; this.type = ''; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = nodes; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  addEventListener(type, fn) { this.handlers[type] = fn; }
  scrollIntoView() {}
  find(predicate, found = []) { if (predicate(this)) found.push(this); this.children.forEach(c => c.find(predicate, found)); return found; }
}

const packageRow = overrides => ({
  id: 'a'.repeat(32), email: 'buyer@example.test', plan_id: 'basic', status: 'active', environment: 'production',
  purchase_reference: 'LSV_x', issued_at: '2026-12-04T10:00:00Z', expires_at: '2027-01-03T10:00:00Z',
  max_devices: 5, allocated_count: 1, has_key: true, key_tied_to: 'abcdef1234', has_link: true,
  allocations: [{id: 'slot1', slot: 1, device_hint: 'abcdef1234', allocated_at: '2026-12-04T10:00:00Z', via: 'key'}], ...overrides,
});

async function open({packages = [packageRow({})], regenerate = {success: true, key: true, link: false, sessions_revoked: 0, emailed: false}, confirm = () => true, networkDown = false}) {
  const nodes = {};
  const requests = [];
  const confirms = [];
  const document = {
    getElementById: id => (nodes[id] ||= new Node('div')),
    createElement: tag => new Node(tag),
    createTextNode: text => Object.assign(new Node('#text'), {_text: String(text)}),
    querySelector: () => ({content: 'csrf-token'}),
  };
  const context = vm.createContext({
    document, location: {hash: ''}, console, Number, Date, JSON, String, Promise,
    window: {confirm: message => { confirms.push(message); return confirm(message); }},
    fetch: async (url, options = {}) => {
      requests.push({url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null, headers: options.headers});
      if (url.startsWith('/api/laptopseal/vendor-packages/regenerate')) {
        if (networkDown) throw new Error('offline');
        return {ok: regenerate.success, json: async () => regenerate};
      }
      if (url.startsWith('/api/laptopseal/vendor-packages?')) return {ok: true, json: async () => ({packages})};
      if (url.startsWith('/api/laptopseal/vendor-packages/overview')) return {ok: true, json: async () => ({summary: {live: 0, active: 0, expired: 0, slots_used: 0, slots_total: 0, keys_unused: 0, no_key_yet: 0, live_revenue_naira: 0}, packages: []})};
      return {ok: true, json: async () => ({licenses: [], configured: false})};
    },
  });
  for (const id of ['vpQuery', 'vpAdminPassword', 'vpMessage', 'vpResults', 'vpTableWrap']) document.getElementById(id);
  nodes.vpStatus = Object.assign(new Node('select'), {value: 'all'});
  nodes.vpLiveOnly = Object.assign(new Node('input'), {checked: true});
  vm.runInContext(script, context);
  await flush();
  nodes.vpQuery.value = 'buyer@example.test';
  await context.findVendorPackages();
  await flush();
  const buttons = () => nodes.vpResults.find(n => n.tag === 'button');
  const button = label => buttons().find(b => b.textContent === label);
  return {nodes, requests, confirms, buttons, button, checkbox: () => nodes.vpResults.find(n => n.type === 'checkbox')[0]};
}

const posts = t => t.requests.filter(r => r.method === 'POST');

test('an active package gets New key, New link and New key + link beside Unbind', async () => {
  const t = await open({});
  assert.deepEqual(t.buttons().map(b => b.textContent), ['Unbind', 'New key', 'New link', 'New key + link']);
  assert.match(t.nodes.vpResults.textContent, /Leaked\? Make new access\. The old one stops working at once\./);
  assert.match(t.nodes.vpResults.textContent, /Also email the buyer the new access/);
  assert.equal(t.checkbox().checked, false);                     // not ticked unless you choose
});

test('an expired or revoked package offers no renew buttons', async () => {
  for (const status of ['revoked', 'expired']) {
    const t = await open({packages: [packageRow({status})]});
    assert.deepEqual(t.buttons().map(b => b.textContent), ['Unbind'], status);
  }
});

test('without the admin password nothing is asked and nothing is sent', async () => {
  const t = await open({});
  t.nodes.vpAdminPassword.value = '';
  await t.button('New key').handlers.click();
  assert.match(t.nodes.vpMessage.textContent, /Enter your admin password first/);
  assert.deepEqual([t.confirms.length, posts(t).length], [0, 0]);
});

test('the warning says exactly what will happen, and Cancel sends nothing', async () => {
  const t = await open({confirm: () => false});
  t.nodes.vpAdminPassword.value = 'secret';
  await t.button('New key').handlers.click();
  assert.equal(posts(t).length, 0);
  assert.match(t.confirms[0], /Make new key for this basic package \(buyer@example\.test\)\?/);
  assert.match(t.confirms[0], /OLD KEY stops working at once/);
  assert.match(t.confirms[0], /next online check until the new key is typed into it/);
  assert.match(t.confirms[0], /use Unbind for any laptop you do not recognise/);
  assert.doesNotMatch(t.confirms[0], /OLD LINK/);
  await t.button('New link').handlers.click();
  assert.match(t.confirms[1], /Make new link/);
  assert.match(t.confirms[1], /OLD LINK stops working at once and any phone sign-in made with it is ended/);
  assert.match(t.confirms[1], /Laptops that are already activated are not affected/);
  assert.doesNotMatch(t.confirms[1], /OLD KEY/);
  await t.button('New key + link').handlers.click();
  assert.match(t.confirms[2], /key AND link/);
  assert.match(t.confirms[2], /OLD KEY/);
  assert.match(t.confirms[2], /OLD LINK/);
  assert.equal(posts(t).length, 0);
});

test('confirming sends the right choice, the package, the security token and the password', async () => {
  const cases = [['New key', {key: true, link: false}], ['New link', {key: false, link: true}], ['New key + link', {key: true, link: true}]];
  for (const [label, expected] of cases) {
    const t = await open({regenerate: {success: true, key: expected.key, link: expected.link, sessions_revoked: 2, emailed: false}});
    t.nodes.vpAdminPassword.value = 'the-password';
    await t.button(label).handlers.click();
    const [post] = posts(t);
    assert.equal(post.url, '/api/laptopseal/vendor-packages/regenerate');
    assert.deepEqual(post.body, {package_id: 'a'.repeat(32), ...expected, send_email: false, admin_password: 'the-password'});
    assert.equal(post.headers['X-CSRF-Token'], 'csrf-token');
    assert.equal(t.nodes.vpAdminPassword.value, '');             // the password is cleared afterwards
  }
});

test('the email box is only honoured when ticked', async () => {
  const t = await open({regenerate: {success: true, key: true, link: false, sessions_revoked: 0, emailed: true}});
  t.nodes.vpAdminPassword.value = 'x';
  t.checkbox().checked = true;
  await t.button('New key').handlers.click();
  assert.equal(posts(t)[0].body.send_email, true);
  assert.match(t.nodes.vpMessage.textContent, /The buyer was emailed\./);
});

test('the result message is plain: what was renewed, sign-ins ended, and whether the buyer was told', async () => {
  const quiet = await open({regenerate: {success: true, key: true, link: true, sessions_revoked: 3, emailed: false}});
  quiet.nodes.vpAdminPassword.value = 'x';
  await quiet.button('New key + link').handlers.click();
  await flush();
  const text = quiet.nodes.vpMessage.textContent;
  assert.match(text, /New key and link made\. The old one no longer works\./);
  assert.match(text, /3 phone sign-in\(s\) ended\./);
  assert.match(text, /The buyer has NOT been emailed yet/);
  assert.match(text, /Already paid\? Resend my access/);
  assert.ok(quiet.requests.filter(r => r.url.startsWith('/api/laptopseal/vendor-packages?')).length >= 2);   // the list was refreshed
  const keyOnly = await open({regenerate: {success: true, key: true, link: false, sessions_revoked: 0, emailed: false}});
  keyOnly.nodes.vpAdminPassword.value = 'x';
  await keyOnly.button('New key').handlers.click();
  assert.doesNotMatch(keyOnly.nodes.vpMessage.textContent, /phone sign-in/);
});

test('a refusal from the server is shown as it is, and a lost connection says so', async () => {
  const refused = await open({regenerate: {success: false, error: 'This package is expired or revoked, so there is nothing to renew.'}});
  refused.nodes.vpAdminPassword.value = 'x';
  await refused.button('New key').handlers.click();
  assert.equal(refused.nodes.vpMessage.textContent, 'This package is expired or revoked, so there is nothing to renew.');
  assert.equal(refused.nodes.vpAdminPassword.value, '');
  const broken = await open({networkDown: true});
  broken.nodes.vpAdminPassword.value = 'x';
  await broken.button('New key').handlers.click();
  assert.equal(broken.nodes.vpMessage.textContent, 'Connection failed. Try again.');
  assert.equal(broken.nodes.vpAdminPassword.value, '');
});

test('nothing the server sends is ever put into the page as code', async () => {
  const nasty = '<img src=x onerror=alert(1)>@example.test';
  const t = await open({packages: [packageRow({email: nasty})]});
  assert.ok(t.nodes.vpResults.textContent.includes(nasty));
  t.nodes.vpAdminPassword.value = 'x';
  await t.button('New key').handlers.click();
  assert.ok(t.confirms[0].includes(nasty));                        // shown to a person, never executed
  const block = script.slice(script.indexOf('function renderRegenerateRow'), script.indexOf('let vendorOverview'));
  assert.doesNotMatch(block, /innerHTML/);
});
