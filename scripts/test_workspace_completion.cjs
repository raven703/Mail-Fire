/* Targeted event/math checks. Run with Node's optional-chaining flag on Node 12. */
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const read = name => fs.readFileSync(path.join(__dirname, '../static/mice/', name), 'utf8');

async function approvals() {
  const source = read('dialogs.js');
  const handlers = {}, notices = [];
  let accept, posts = 0;
  const context = {WeakSet, document: {addEventListener: (name, fn) => { handlers[name] = fn; }},
    window: {addEventListener() {}}, editorNotice: () => {notices.push(1);return new Promise(resolve => {accept = resolve;});}};
  vm.runInNewContext(source.slice(source.indexOf('  const pendingApproval'), source.indexOf('  function categoryDraft')), context);
  const button = {dataset: {confirm: 'confirm'}, textContent: 'Approve', disabled: false};
  const form = {id: 'approve-examples', isConnected: true, ids: ['a','b'],
    requestSubmit(original) {
      assert.strictEqual(original, button);
      const event = makeEvent();
      handlers.submit(event);
      if (!event.cancelled) posts++;
    }};
  const makeEvent = () => ({target: form, submitter: button,
    preventDefault() {this.cancelled = true;}, stopImmediatePropagation() {}});
  let done = handlers.submit(makeEvent());
  await handlers.submit(makeEvent());
  assert.equal(notices.length, 1);
  accept(false); await done;
  assert.equal(posts, 0);
  done = handlers.submit(makeEvent()); accept(true); await done;
  await handlers.submit(makeEvent());
  assert.equal(posts, 1);
  assert.deepEqual(form.ids, ['a','b']);
  let deletes = 0;
  const deletion = {detail: {question: 'delete', elt: {closest: () => form, isConnected: true},
    issueRequest: () => {deletes++;}}, preventDefault() {}};
  done = handlers['htmx:confirm'](deletion);
  await handlers['htmx:confirm'](deletion);
  accept(false); await done;
  assert.equal(deletes, 0);
  done = handlers['htmx:confirm'](deletion); accept(true); await done;
  await handlers['htmx:confirm'](deletion);
  assert.equal(deletes, 1);
}

function queue() {
  const source = read('analyst-dashboard.js');
  const fn = source.slice(source.indexOf('    function paintQueue(dt)'), source.indexOf('    populate(data);'));
  let count = 0, smallest = 100;
  const canvas = {width: 432, height: 480};
  const pen = {clearRect() {}, beginPath() {}, moveTo() {}, fill() {},
    arc(x,y,r) {count++;smallest=Math.min(smallest,r);assert.ok(x>=0&&x<=432&&y>=0&&y<=480);}};
  const context = {pen, canvas, moving: true, queuePhase: 0, queuePalette: [['blue','red']], Math};
  vm.runInNewContext(fn + 'globalThis.paint=paintQueue;', context);
  for (const size of [0,1,180,181,10000]) {
    count = 0; context.queueSize = size; context.paint(16); assert.equal(count, size);
  }
  assert.ok(smallest < 2);
  // Only the central queue implementation may differ from the previously reviewed dashboard.
  const baseline = require('child_process').execFileSync('git', ['show','9a37e2c:static/mice/analyst-dashboard.js'],
    {cwd: path.join(__dirname,'..'), encoding:'utf8'});
  const outside = s => s.slice(0,s.indexOf('    const cloud=')) + s.slice(s.indexOf('    populate(data);'));
  assert.equal(outside(source), outside(baseline));
}

async function preferences() {
  const source = read('preferences.js');
  const start = source.indexOf('  const user =');
  const end = source.indexOf("  document.addEventListener('DOMContentLoaded'");
  const store = new Map(), timers = new Map();
  let timer = 0, posts = [];
  const context = {document: {documentElement: {dataset: {uiUser:'u'}}, getElementById: () => null},
    window: {addEventListener() {}}, localStorage: {getItem: k=>store.get(k),setItem: (k,v)=>store.set(k,v)},
    Promise, URLSearchParams, setTimeout: fn=>{timers.set(++timer,fn);return timer;},
    clearTimeout: id=>timers.delete(id), fetch: async (url, options)=>{posts.push(options);return {ok:true};}};
  vm.runInNewContext(source.slice(start,end)+'workspaceURL="/preferences";csrfToken="token";', context);
  for(let i=0;i<100;i++)context.window.micePreferences.set('minutes', String(i%120+1));
  assert.equal(posts.length,0);
  assert.equal(timers.size,1);
  await [...timers.values()][0]();
  assert.equal(posts.length,1);
  assert.equal(JSON.parse(posts[0].body.get('workspace')).minutes,'100');
}

function columnsAndBreadcrumbs() {
  const table = read('table-resize.js');
  const arrange = table.slice(table.indexOf('      function arrange(next)'), table.indexOf('      try { arrange'));
  const row = {append(...cells) {this.cells=cells;}};
  const group = {append(...cols) {this.cols=cols;}};
  const context = {headings: [0,1,2], originalOrder: [0,1,2], first: 1, order: [0,1,2],
    columns: ['select','risk','policy'], rows: [[row,['checkbox','risk-cell','policy-cell']]], group};
  vm.runInNewContext(arrange+'globalThis.reorder=arrange;', context);
  context.reorder([0,2,1]);
  assert.deepEqual(row.cells,['checkbox','policy-cell','risk-cell']);
  assert.deepEqual(group.cols,['select','policy','risk']);
  context.reorder([2,0,1]);
  assert.deepEqual(row.cells,['checkbox','policy-cell','risk-cell']);
  context.reorder([0,1,2]);
  assert.deepEqual(row.cells,['checkbox','risk-cell','policy-cell']);
  const source = read('workspace-options.js');
  const crumbs = source.slice(source.indexOf('  function breadcrumbs()'),source.indexOf('  function init()'));
  let inserted = [], processed = 0;
  const title = {parentNode: {querySelectorAll: () => []},before: (...nodes)=>{inserted=nodes;}};
  const nav = {pathname:'/messages/',querySelector:()=>({textContent:'Письма'})};
  const document = {querySelector: selector => selector === '[data-workspace-title]' ? title :
    selector.startsWith('.mice-navigation') ? nav : null, createElement:()=>({dataset:{}})};
  const ctx = {document,location:{pathname:'/messages/abc/'},window:{htmx:{process(){processed++;}}}};
  vm.runInNewContext(crumbs+'globalThis.crumbs=breadcrumbs;',ctx);
  ctx.crumbs();
  assert.equal(inserted[0].href,'/messages/');
  assert.equal(title.textContent,'Карточка письма');
  assert.equal(processed,1);
  ctx.location.pathname='/messages/';ctx.crumbs();
  assert.equal(title.textContent,'Письма');
}

(async () => {await approvals();queue();await preferences();columnsAndBreadcrumbs();console.log('Approval, exact Canvas queue, debounced preferences, columns and breadcrumbs passed');})()
  .catch(error => {console.error(error);process.exitCode=1;});