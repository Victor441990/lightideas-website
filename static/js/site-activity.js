/* Our own site activity counter (see site_analytics.py). It sends tiny, anonymous events to this website only:
     visit           once per browser session, with where the visitor came from
     plan_click      one of the four price buttons
     download_click  the LaptopSeal download link (sent before the browser leaves for the download)
     link_click      WhatsApp, phone, email and links to other websites
   No cookies, no third party, nothing typed into a form is ever read. Written in plain older-browser-safe
   JavaScript on purpose. Add ?notrack=1 to any page address to stop counting THIS browser (?notrack=0 undoes it). */
(function () {
  'use strict';
  var ENDPOINT = '/api/site-activity/event';
  var PLANS = ['single', 'basic', 'business', 'unlimited'];

  function session() { try { var s = window.sessionStorage; s.setItem('__ls', '1'); s.removeItem('__ls'); return s; } catch (e) { return null; } }
  function persistent() { try { return window.localStorage; } catch (e) { return null; } }
  var store = session();
  var saved = persistent();
  function read(key) { try { return store ? store.getItem(key) : null; } catch (e) { return null; } }
  function write(key, value) { try { if (store) store.setItem(key, value); } catch (e) { /* storage blocked: carry on */ } }

  function parseQuery(search) {
    var out = {};
    String(search || '').replace(/^\?/, '').split('&').forEach(function (pair) {
      if (!pair) return;
      var at = pair.indexOf('=');
      var name = decodeURIComponent((at < 0 ? pair : pair.slice(0, at)).replace(/\+/g, ' '));
      var value = at < 0 ? '' : decodeURIComponent(pair.slice(at + 1).replace(/\+/g, ' '));
      out[name] = value;
    });
    return out;
  }
  var params = {};
  try { params = parseQuery(location.search); } catch (e) { params = {}; }

  // Opt out of counting this browser (for you and your staff), or when the browser says Do Not Track.
  try {
    if (params.notrack === '1' && saved) saved.setItem('ls_no_track', '1');
    if (params.notrack === '0' && saved) saved.removeItem('ls_no_track');
    if ((saved && saved.getItem('ls_no_track') === '1') || navigator.doNotTrack === '1' || window.doNotTrack === '1') return;
  } catch (e) { /* if storage is blocked we simply count */ }

  function stripWww(host) { return String(host || '').toLowerCase().replace(/^www\./, ''); }
  function externalHost(url) {
    if (!url) return '';
    var a = document.createElement('a');
    a.href = url;
    var host = stripWww(a.hostname);
    return host && host !== stripWww(location.hostname) ? host : '';
  }

  // Where the visitor came from: a tagged link (utm_*), else the website that sent them. Remembered for the session.
  function source() {
    var kept = {};
    try { kept = JSON.parse(read('ls_src') || '{}'); } catch (e) { kept = {}; }
    var fresh = { utm_source: params.utm_source || params.src || '', utm_medium: params.utm_medium || '', utm_campaign: params.utm_campaign || '' };
    if (fresh.utm_source || fresh.utm_medium || fresh.utm_campaign) {
      kept = { utm_source: fresh.utm_source, utm_medium: fresh.utm_medium, utm_campaign: fresh.utm_campaign, ref: '' };
      write('ls_src', JSON.stringify(kept));                          // a tagged link always wins
    } else if (!read('ls_src')) {
      kept = { utm_source: '', utm_medium: '', utm_campaign: '', ref: externalHost(document.referrer) };
      write('ls_src', JSON.stringify(kept));
    }
    return kept;
  }

  function send(event, key) {
    var s = source();
    var body = JSON.stringify({ event: event, key: key || '', page: location.pathname,
      utm_source: s.utm_source || '', utm_medium: s.utm_medium || '', utm_campaign: s.utm_campaign || '', ref: s.ref || '' });
    try {
      if (navigator.sendBeacon && navigator.sendBeacon(ENDPOINT, new Blob([body], { type: 'application/json' }))) return;
    } catch (e) { /* fall through to fetch */ }
    try {
      fetch(ENDPOINT, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body, keepalive: true, credentials: 'same-origin' })
        .catch(function () {});
    } catch (e) { /* never let counting break a page */ }
  }

  function anchorOf(node) {
    while (node && node !== document) {
      if (node.tagName === 'A' && node.href) return node;
      node = node.parentNode;
    }
    return null;
  }

  // Decide what a click on a link means, or null to ignore it.
  function classify(a) {
    var explicit = a.getAttribute('data-track-event');
    if (explicit) return [explicit, a.getAttribute('data-track-key') || ''];
    if (a.hostname === location.hostname) {
      if (a.pathname === '/laptopseal/download') return ['download_click', 'laptopseal'];
      if (a.pathname === '/laptopseal/vendor/purchase') {
        var plan = parseQuery(a.search).plan;
        if (PLANS.indexOf(plan) >= 0) return ['plan_click', plan];
      }
      return null;
    }
    if (location.pathname === '/links') return null;                  // the links page counts its own links
    if (a.protocol === 'tel:') return ['link_click', 'phone'];
    if (a.protocol === 'mailto:') return ['link_click', 'email'];
    if (/(^|\.)wa\.me$|(^|\.)whatsapp\.com$/i.test(a.hostname)) return ['link_click', 'whatsapp'];
    if (a.protocol === 'http:' || a.protocol === 'https:') return ['link_click', 'out:' + a.hostname.toLowerCase()];
    return null;
  }

  function onClick(event) {
    try {
      if (event.type === 'auxclick' && event.button !== 1) return;    // only a middle click opens a link
      var a = anchorOf(event.target);
      if (!a) return;
      var found = classify(a);
      if (found) send(found[0], found[1]);
    } catch (e) { /* never let counting break a click */ }
  }
  try {
    document.addEventListener('click', onClick, true);
    document.addEventListener('auxclick', onClick, true);
    if (!read('ls_visit')) {                                           // one visit per browser session
      write('ls_visit', '1');
      send('visit', '');
    }
  } catch (e) { /* ignore */ }
}());
