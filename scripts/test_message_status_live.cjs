/* DOM-free polling regression. Visual browser acceptance is separate. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const callbacks = {};
const winCallbacks = {};
const timers = new Map();
let nextTimer = 0, fetches = 0, updates = 0, pending, requestedUrl;
function node(text, className = '', hidden = false) {
  let value = text;
  return { className, hidden, get textContent() { return value; },
    set textContent(v) { updates++; value = v; } };
}
const nodes = {
  '[data-live-status]': node('Ожидает обработки', 'badge PENDING'),
  '[data-live-reason]': node('', 'table-secondary', true),
  '[data-live-severity]': node('', 'badge ', true),
  '[data-live-risk]': node('', 'risk-score', true),
  '[data-live-no-risk]': node('—'),
  '[data-live-attachments]': node('0'),
  '[data-live-incidents]': node('0'),
};
const checkbox = {checked: true};
const row = {isConnected: true, dataset: {messageId: 'message-1'},
  querySelector: key => nodes[key], checkbox};
const table = {isConnected: true, dataset: {messageStatusUrl: '/api/messages/statuses/'},
  querySelectorAll: () => [row], scrollLeft: 120};
let current = table;
const document = {hidden: false, querySelector: () => current,
  addEventListener: (name, fn) => callbacks[name] = fn};
const window = {location: {href: 'http://localhost/messages/?q=abc'},
  addEventListener: (name, fn) => winCallbacks[name] = fn};
const context = {document, window, URL, AbortController,
  setTimeout: (fn, delay) => {const id = ++nextTimer; timers.set(id, {fn, delay}); return id;},
  clearTimeout: id => timers.delete(id),
  fetch: (url, opts) => { fetches++; requestedUrl = url;
    return new Promise(resolve => pending = {resolve, opts}); }};
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/mice/message-status-live.js'), 'utf8'), context);
const result = {state: 'PROCESSING', label: 'Обрабатывается', reason: '', severity: 'HIGH',
  risk: 90, attachments: 1, incidents: 1};
function response(data) {return {ok: true, headers: {get: () => 'application/json'},
  json: async () => ({rows: {'message-1': data}})};}
function tick() {
  const entry = [...timers.entries()].sort((a,b) => a[1].delay - b[1].delay)[0];
  assert.ok(entry, 'poll scheduled');
  timers.delete(entry[0]);
  return entry[1].fn();
}
(async () => {
  callbacks.DOMContentLoaded();
  let wait = tick();
  assert.equal(fetches, 1);
  assert.equal(requestedUrl.searchParams.get('id'), 'message-1');
  pending.resolve(response(result));
  await wait;
  assert.equal(nodes['[data-live-status]'].textContent, 'Обрабатывается');
  assert.equal(nodes['[data-live-risk]'].textContent, '90/100');
  assert.equal(nodes['[data-live-no-risk]'].hidden, true);
  assert.equal(nodes['[data-live-incidents]'].textContent, '1');
  assert.equal(checkbox.checked, true);
  assert.equal(table.scrollLeft, 120);
  const oldUpdates = updates;
  wait = tick();
  pending.resolve(response(result));
  await wait;
  assert.equal(updates, oldUpdates, 'unchanged data must not rewrite cells');
  wait = tick();
  document.hidden = true;
  callbacks.visibilitychange();
  assert.equal(pending.opts.signal.aborted, true);
  pending.resolve(response({...result, label: 'stale'}));
  await wait;
  assert.equal(nodes['[data-live-status]'].textContent, 'Обрабатывается');
  assert.equal(timers.size, 0);
  document.hidden = false;
  callbacks.visibilitychange();
  wait = tick();
  current = null;
  table.isConnected = false;
  callbacks['htmx:beforeCleanupElement']({detail: {elt: table}});
  pending.resolve(response({...result, label: 'stale navigation'}));
  await wait;
  assert.equal(nodes['[data-live-status]'].textContent, 'Обрабатывается');
  assert.equal(timers.size, 0);
  callbacks['htmx:afterSettle']();
  assert.equal(timers.size, 0);
  console.log('Live message status polling checks passed.');
})().catch(err => {console.error(err); process.exitCode = 1;});
