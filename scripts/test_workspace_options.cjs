/* Exercise actual handlers with a stale boosted path, without network or a DOM. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../static/mice/workspace-options.js'), 'utf8');
const store = new Map([['mice.options.u./messages/', 'q=obsolete']]);
const storage = {
  getItem: key => store.get(key), setItem: (key, value) => store.set(key, value),
  removeItem: key => store.delete(key)
};
function open(user, path, localStorage = storage) {
  const events = {}, writes = [];
  const location = new URL(path, 'https://mice.test');
  location.replace = url => { location.href = new URL(url, location); };
  const profile = {remember: '1', '/messages/': 'q=database'};
  const window = {micePreferences: {
    ready: Promise.resolve(), get: key => profile[key],
    set(key, value) { writes.push(key); profile[key] = String(value); }
  }};
  const document = {
    documentElement: {dataset: {uiUser: user}}, querySelector: () => null, querySelectorAll: () => [],
    addEventListener(name, fn) { events[name] = fn; }, dispatchEvent() {}
  };
  vm.runInNewContext(source, {document, location, window, localStorage, URL, URLSearchParams, Event});
  events['mice:preferences-loaded']();
  function swap(path, selector = 'form[data-live-filter]', status = 200) {
    location.href = new URL(path, location);
    const elt = {matches: selectors => selectors.split(',').includes(selector)};
    const detail = {requestConfig: {verb: 'get', elt}, xhr: {status}, target: {id: 'record-results'}};
    events['htmx:afterSwap']({detail});
    events['htmx:afterSettle']({detail});
  }
  function request(path, period = false) {
    const link = new URL(path, location);
    const href = Object.getOwnPropertyDescriptor(URL.prototype, "href");
    Object.defineProperty(link, "href", {get: href.get, set(value) { href.set.call(link, new URL(value, location)); }});
    link.matches = () => true;
    link.dataset = period ? {periodHref: link.href} : {};
    const detail = {elt: link, path: link.pathname, verb: 'get', boosted: true};
    events['htmx:configRequest']({detail});
    return new URL(detail.path, location);
  }
  return {location, swap, request, writes, disable() {
    events.change({target: {dataset: {option: 'remember'}, checked: false}});
  }};
}
const app = open('u', '/messages/');
assert.equal(app.location.search, '');
const messages = 'q=договор+-example.org&view=threads&sort=risk&order=asc&page_size=100&range=168';
const incidents = 'category=A&category=B&status=&range=custom&start=2026-12-01&end=2026-12-02&start_offset=180&end_offset=180';
app.swap('/messages/?' + messages + '&page=3&cursor=obsolete&internal=1');
app.swap('/incidents/?' + incidents);
app.swap('/messages/', 'a');
app.swap('/messages/?q=failed', 'form[data-live-filter]', 400);
for (const query of ['scope=mine', 'message_id=123', 'ueba_profile=abc', 'contact=a&peer=b']) {
  app.swap('/messages/?' + query);
  assert.equal(app.request('/messages/?' + query).search, '?' + query);
}
assert.equal(app.request('/messages/?q=explicit').search, '?q=explicit');
assert.equal(app.request('/incidents/?range=24', true).searchParams.toString(), incidents);
assert.equal(app.request('/messages/?range=custom&start=old', true).searchParams.toString(),
  new URLSearchParams(messages).toString());
assert.equal(open('u', '/messages/').location.searchParams.get('q'), 'договор -example.org');
assert.equal(open('u', '/messages/?q=direct').location.search, '?q=direct');
assert.equal(open('other', '/messages/').location.search, '');
app.swap('/incidents/?range=24', 'a[data-reset-filters]');
assert.equal(app.request('/incidents/').search, '');
assert.equal(app.request('/messages/').searchParams.get('view'), 'threads');
app.swap('/incidents/?' + incidents);
assert.deepEqual(app.writes, []);
app.disable();
assert.deepEqual(app.writes, ['remember']);
for (const path of ['/messages/', '/incidents/']) assert.equal(open('u', path).location.search, '');
const blocked = open('u', '/messages/', new Proxy({}, {get() { throw Error('blocked'); }}));
blocked.swap('/messages/?q=ok');
blocked.disable();
console.log('Workspace filters, navigation, isolation, reset and unavailable storage passed');
