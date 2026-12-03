// The activation-link landing page and the portal, run against a fake browser. No network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.join(__dirname, '..', 'static', 'js', name), 'utf8');
const TOKEN = 'AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_AbCdE';       // 43 URL-safe characters
assert.equal(TOKEN.length, 43);

function element(id) {
  return {
    id, hidden: false, textContent: '', value: '', disabled: false, handlers: {}, className: '',
    classList: {toggle() {}, add() {}, remove() {}},
    addEventListener(type, handler) { this.handlers[type] = handler; },
    replaceChildren() {}, append() {}, querySelector() { return element('inner'); },
    getAttribute() { return null; }, srcObject: null, play: async () => {},
  };
}

// ---------------------------------------------------------------- landing page
function landing({hash, response}) {
  const elements = {};
  const calls = [];
  const replaced = [];
  const assigned = [];
  const context = {
    document: {getElementById: id => (elements[id] ||= element(id))},
    window: {location: {hash, pathname: '/laptopseal/vendor/link', assign: value => assigned.push(value)}},
    history: {replaceState: (...args) => replaced.push(args)},
    fetch: async (url, request) => {
      calls.push({url, request, body: JSON.parse(request.body)});
      return response;
    },
  };
  context.window.history = context.history;
  vm.runInNewContext(read('laptopseal-vendor-link.js'), context);
  return {elements, calls, replaced, assigned};
}

const ok = {ok: true, json: async () => ({authenticated: true, scoped: true})};
const refused = {ok: false, json: async () => ({error: 'This link is not valid or has expired.'})};
const tick = () => new Promise(resolve => setImmediate(resolve));

test('landing page: nothing is sent when the page loads, even with a valid token', () => {
  const page = landing({hash: '#t=' + TOKEN, response: ok});
  assert.equal(page.calls.length, 0);
  assert.equal(page.elements.continue.disabled, false);       // ready, but waiting for the click
  assert.equal(typeof page.elements.continue.handlers.click, 'function');
});

test('landing page: Continue sends the token once, in the body, never in the address', async () => {
  const page = landing({hash: '#t=' + TOKEN, response: ok});
  await page.elements.continue.handlers.click();
  assert.equal(page.calls.length, 1);
  assert.equal(page.calls[0].url, '/api/laptopseal/vendor/link/exchange');
  assert.equal(page.calls[0].request.method, 'POST');
  assert.equal(page.calls[0].body.token, TOKEN);
  assert.ok(!page.calls[0].url.includes(TOKEN));
  assert.equal(page.calls[0].request.credentials, 'same-origin');
  assert.equal(page.calls[0].request.cache, 'no-store');
});

test('landing page: the token leaves the address bar before going to the scanner', async () => {
  const page = landing({hash: '#t=' + TOKEN, response: ok});
  await page.elements.continue.handlers.click();
  assert.equal(page.replaced.length, 1);
  assert.equal(page.replaced[0][2], '/laptopseal/vendor/link');   // path only, no #t=...
  assert.deepEqual(page.assigned, ['/laptopseal/vendor#scan']);
});

test('landing page: a refused link shows a message, stays put and can be retried', async () => {
  const page = landing({hash: '#t=' + TOKEN, response: refused});
  await page.elements.continue.handlers.click();
  assert.match(page.elements.notice.textContent, /not valid or has expired/);
  assert.equal(page.elements.continue.disabled, false);
  assert.equal(page.replaced.length, 0);
  assert.deepEqual(page.assigned, []);
});

test('landing page: a missing or malformed token is treated as an incomplete link', () => {
  for (const hash of ['', '#', '#t=', '#t=short', '#t=' + TOKEN + 'x', '#t=' + TOKEN + '&a=1',
                      '#x=' + TOKEN, '#t=' + TOKEN.slice(0, 42) + '!']) {
    const page = landing({hash, response: ok});
    assert.equal(page.calls.length, 0, hash);
    assert.equal(page.elements.continue.handlers.click, undefined, hash);   // nothing is even wired up
    assert.match(page.elements.notice.textContent, /incomplete/, hash);
  }
});

test('landing page: a network failure is reported and nothing breaks', async () => {
  const failing = landing({hash: '#t=' + TOKEN, response: {ok: true, json: async () => { throw new Error('boom'); }}});
  await failing.elements.continue.handlers.click();
  assert.equal(failing.elements.continue.disabled, false);
  assert.ok(failing.elements.notice.textContent.length > 0);
  assert.deepEqual(failing.assigned, []);
});

// ---------------------------------------------------------------- portal
async function portal({session, packages = [], hash = ''}) {
  const elements = {'resend-email': element('resend-email')};   // the script reads it only on submit
  const calls = [];
  const context = {
    document: {
      getElementById: id => (elements[id] ||= element(id)),
      createElement: () => Object.assign(element('made'), {getContext: () => null}),
    },
    window: {location: {hash, pathname: '/laptopseal/vendor', search: ''}, isSecureContext: true},
    history: {replaceState() {}}, navigator: {}, performance: {now: () => 0},
    requestAnimationFrame() {}, setTimeout, URL, JSON, Date, Promise,
    fetch: async (url, request = {}) => {
      calls.push({url, method: request.method || 'GET', body: request.body ? JSON.parse(request.body) : null});
      if (url.endsWith('/session')) return session;
      if (url.endsWith('/packages')) return {ok: true, json: async () => ({packages})};
      if (url.endsWith('/resend')) return {ok: true, json: async () => ({message: 'Sent if it exists.'})};
      return {ok: true, json: async () => ({})};
    },
  };
  vm.runInNewContext(read('laptopseal-vendor.js'), context);
  for (let i = 0; i < 12; i += 1) await tick();               // let the start-up promises settle
  const visible = Object.keys(elements).filter(id => id.startsWith('view-') && !elements[id].hidden);
  return {elements, calls, visible};
}

const aPackage = {id: 'p1', plan_id: 'basic', max_devices: 5, allocated_count: 1, remaining_slots: 4,
                  status: 'active', expires_at: '2027-01-03T00:00:00Z'};

test('portal: a link session goes straight to ready-to-scan, with no code step at all', async () => {
  const session = {ok: true, json: async () => ({authenticated: true, csrf_token: 'c'.repeat(43),
                                                  scoped: true, package_id: 'p1'})};
  const result = await portal({session, packages: [aPackage]});
  assert.deepEqual(result.visible, ['view-scanner']);
  assert.match(result.elements.notice.textContent, /Ready to scan/);
  assert.ok(result.calls.every(call => !call.url.includes('/auth/')), 'no sign-in code request');
});

test('portal: an ordinary signed-in session still opens the package list', async () => {
  const session = {ok: true, json: async () => ({authenticated: true, csrf_token: 'c'.repeat(43), scoped: false})};
  const result = await portal({session, packages: [aPackage]});
  assert.deepEqual(result.visible, ['view-dashboard']);
});

test('portal: with no session it offers to email the key and link again, never a code box', async () => {
  const session = {ok: false, json: async () => ({error: 'Vendor authentication required.'})};
  const result = await portal({session});
  assert.deepEqual(result.visible, ['view-resend']);
  assert.ok(result.calls.every(call => !call.url.includes('/auth/')), 'no sign-in code request');
});

test('portal: the resend form asks the server to email the same access and shows its neutral answer', async () => {
  const session = {ok: false, json: async () => ({error: 'x'})};
  const result = await portal({session});
  result.elements['resend-email'].value = '  buyer@example.test ';
  await result.elements['resend-form'].handlers.submit({preventDefault() {}, submitter: element('b')});
  const call = result.calls.find(item => item.url.endsWith('/resend'));
  assert.equal(call.method, 'POST');
  assert.deepEqual(call.body, {email: 'buyer@example.test'});
  assert.equal(result.elements.notice.textContent, 'Sent if it exists.');
});

test('portal: after approving a laptop the next laptop is one tap away', async () => {
  const session = {ok: true, json: async () => ({authenticated: true, csrf_token: 'c'.repeat(43), scoped: true})};
  const result = await portal({session, packages: [aPackage]});
  result.elements['scan-another'].handlers.click();
  assert.deepEqual(Object.keys(result.elements).filter(id => id.startsWith('view-') && !result.elements[id].hidden),
                   ['view-scanner']);
});
