/* Targeted preference regressions, without browser or dependencies. */
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(require('path').join(__dirname, '../static/mice/workspace-options.js'), 'utf8');
const store = new Map([['mice.options.u.remember', '1']]);
const context = {
  document: {documentElement: {dataset: {uiUser: 'u'}}},
  localStorage: {getItem: k => store.get(k) || null, setItem: (k,v) => store.set(k,String(v))},
  window: {micePreferences: {get: k => store.get('mice.options.u.' + k) || null,
    set: (k,v) => store.set('mice.options.u.' + k, v === null ? null : String(v))}},
  location: {pathname: '/messages/', search: '?range=all'},
  URL, URLSearchParams
};
vm.runInNewContext(source.slice(0, source.indexOf("  document.addEventListener('click'")) +
  'globalThis.preferences={record,restore};})();', context);
context.preferences.record();
assert.equal(store.get('mice.options.u./messages/'), 'range=all');
store.set('mice.options.u./messages/', 'q=old&cursor=obsolete&category=A');
for (const query of ['scope=mine', 'message_id=123', 'ueba_profile=abc', 'q=explicit']) {
  const link = new URL('http://localhost/messages/?' + query);
  context.preferences.restore(link);
  assert.equal(link.search.slice(1), query);
}
const link = new URL('http://localhost/messages/');
context.preferences.restore(link);
assert.equal(link.searchParams.get('q'), 'old');
assert.equal(link.searchParams.has('cursor'), false);
link.dataset = {};
link.search = '';
context.preferences.restore(link);
store.set('mice.options.u./messages/', 'q=new');
context.preferences.restore(link);
assert.equal(link.searchParams.get('q'), 'new');
store.set('mice.options.u.remember', '0');
context.preferences.restore(link);
assert.equal(link.searchParams.has('q'), false);
console.log('Workspace preference regressions passed');