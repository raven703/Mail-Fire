/* First-page polling, stale response and selection guards without a browser. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const events = {}, windowEvents = {}, timers = new Map();
let seq = 0, selected = false, calls = 0, swaps = 0, pending, page = '1';
const makeRoot = (contents) => ({
  isConnected: true, dataset: {page, pages: '2', recordResults: 'messages', prefetch: 'false'},
  outerHTML: '<div id="record-results">' + contents + '</div>',
  closest: () => null, contains: () => false, querySelectorAll: () => [],
  querySelector(q) {
    if (q === 'tbody') return {innerHTML: contents};
    if (q.includes('checkbox')) return selected ? {} : null;
    return null;
  },
});
let root = makeRoot('old'), next = makeRoot('new');
const document = {hidden: false, activeElement: null,
  querySelector: q => q.startsWith('#record-results') ? root : null,
  addEventListener(name, fn) { (events[name] ||= []).push(fn); }};
const window = {scrollX: 0, scrollY: 210, scrollTo() {},
  addEventListener(name, fn) { windowEvents[name] = fn; }};
const context = {document, window, location: {href: 'https://mice.test/messages/?q=abc&category=A&category=B'},
  performance: {now: () => 2000}, navigator: {}, URL, URLSearchParams, AbortController,
  setTimeout(fn, delay) { const i = ++seq; timers.set(i, {fn, delay}); return i; },
  clearTimeout: i => timers.delete(i),
  fetch(url, opts) { calls++; assert.equal(url.searchParams.get('q'), 'abc');
    assert.deepEqual(url.searchParams.getAll('category'), ['A','B']);
    assert.equal(opts.headers['X-MICE-List-Live'], '1');
    return new Promise((resolve, reject) => {
      pending = {resolve, opts};
      opts.signal.addEventListener('abort', () => reject(new Error('aborted')));
    }); },
  DOMParser: class { parseFromString() {return {querySelector: () => next};}},
  htmx: {process() {}, swap(old, html, options, callbacks) { swaps++; root = next; callbacks.afterSettleCallback(); }},
};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/mice/list-performance.js'), 'utf8'), context);
function emit(name, detail) { for (const f of events[name] || []) f({detail}); }
function tick() { const [id, timer] = [...timers.entries()].sort((a,b) => a[1].delay - b[1].delay)[0]; timers.delete(id); return timer.fn(); }
const response = () => ({status: 200, ok: true, headers: {get: () => null}, text: async () => next.outerHTML});
(async () => {
  emit('DOMContentLoaded');
  let wait = tick(); assert.equal(calls, 1);
  pending.resolve(response()); await wait; assert.equal(swaps, 1);
  selected = true; await tick(); assert.equal(calls, 1);
  selected = false; wait = tick(); assert.equal(calls, 2);
  next = makeRoot('stale'); windowEvents.popstate(); assert.equal(pending.opts.signal.aborted, true);
  pending.resolve(response()); await wait; assert.equal(swaps, 1);
  assert.equal(timers.size, 1);
  wait = tick(); assert.equal(calls, 3);
  tick(); await wait;
  assert.equal([...timers.values()][0].delay, 20000);
  page = '2'; root = makeRoot('second page'); emit('htmx:afterSettle'); assert.equal(timers.size, 0);
  console.log('List live: first-page swap, filters, selected rows, navigation and pagination OK');
})().catch(err => { console.error(err); process.exitCode = 1; });
