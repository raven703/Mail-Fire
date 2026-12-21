/* Isolated event-level regressions: no browser, network or dependencies. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const listeners = new Map();
const windowListeners = new Map();
let now = 0;
const document = {
  hidden: false,
  addEventListener(name, callback) {
    if (!listeners.has(name)) listeners.set(name, []);
    listeners.get(name).push(callback);
  },
  querySelector() { return null; },
};
const context = {
  document, window: {addEventListener: (name, callback) => windowListeners.set(name, callback)},
  location: {href: 'https://mice.test/messages/'}, navigator: {},
  performance: {now: () => now}, URL, URLSearchParams, Map, AbortController,
  setTimeout: () => 1, clearTimeout() {}, htmx: {process() {}},
};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/mice/list-performance.js'), 'utf8'), context);
function emit(name, detail) {
  const event = {detail, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
  for (const callback of listeners.get(name) || []) callback(event);
  return event;
}
const elt = {matches: () => false, closest: () => null};
const target = {id: 'record-results'};
function start(query, headers = {}) {
  const xhr = {status: 200, abort() { this.aborted = true; }, getResponseHeader: name => headers[name] || null};
  emit('htmx:beforeRequest', {target, elt, xhr,
    requestConfig: {path: '/messages/', formData: new URLSearchParams({q: query}), verb: 'get'}});
  return xhr;
}
const first = start('старый');
const second = start('новый', {'X-MICE-List-Token': 'validated-token'});
const stale = emit('htmx:beforeSwap', {target, xhr: first, shouldSwap: true});
assert.equal(stale.detail.shouldSwap, false);
assert.equal(stale.defaultPrevented, true);
const html = '<div id="record-results">New search</div>';
emit('htmx:beforeSwap', {target, xhr: second, serverResponse: html, shouldSwap: true});
const config = {target, elt, verb: 'get', path: '/messages/', formData: new URLSearchParams({q: 'новый'}), headers: {}};
emit('htmx:configRequest', config);
assert.equal(config.headers['X-MICE-List-Token'], 'validated-token');
const multi = new URLSearchParams('q=новый&category=A&category=B');
const multiConfig = {...config, formData: multi, headers: {},
  get parameters() { throw Error('HTMX proxy must not be iterated'); }};
emit('htmx:configRequest', multiConfig);
assert.deepEqual(multi.getAll('category'), ['A','B']);
assert.equal(multiConfig.headers['X-MICE-List-Token'], undefined);
const reuse = start('новый', {'X-MICE-List-Cache': 'validated', 'X-MICE-List-Token': 'validated-token'});
reuse.status = 204;
const cached = emit('htmx:beforeSwap', {target, xhr: reuse, shouldSwap: false});
assert.equal(cached.detail.serverResponse, html);
assert.equal(cached.detail.shouldSwap, true);
windowListeners.get('popstate')();
assert.equal(reuse.aborted, true);
const historyStale = emit('htmx:beforeSwap', {target, xhr: reuse, shouldSwap: true});
assert.equal(historyStale.detail.shouldSwap, false);
config.headers = {};
emit('htmx:configRequest', config);
assert.equal(config.headers['X-MICE-List-Token'], undefined);
now = 20000;
console.log('Workspace events: stale responses, search reuse, validated 204 and history invalidation OK');