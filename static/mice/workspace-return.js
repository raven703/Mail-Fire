/* Per-tab navigation metadata only: never cache HTML, message text or evidence. */
(() => {
  const root = () => document.getElementById('mice-content');
  const scope = () => root()?.dataset.workspaceUser;
  const key = () => 'mice.workspace-return.v1.' + scope();
  const detail = path => /^\/(?:messages|incidents)\/[A-Za-z0-9_-]+\/$/.test(path) &&
    !['/messages/upload/', '/incidents/claim/', '/incidents/my-work-count/'].includes(path);
  const localUrl = value => {
    try {
      const url = new URL(value, location.href);
      return url.origin === location.origin && !['/', '/logout/'].includes(url.pathname) ? url : null;
    } catch { return null; }
  };
  function read() {
    try { return scope() && JSON.parse(sessionStorage.getItem(key())) || {}; }
    catch { return {}; }
  }
  function write(value) {
    try { if (scope()) sessionStorage.setItem(key(), JSON.stringify(value)); }
    catch { /* Storage may be disabled; normal links remain usable. */ }
  }
  const scrollSelector = '.ui-table-scroll, .mail-text, .policy-category-scroll, [data-restore-scroll]';
  function snapshot() {
    const content = root();
    const visibleRow = [...content.querySelectorAll('tr[data-open-row]')].find(row => {
      const rect = row.getBoundingClientRect();
      return rect.bottom > 80 && rect.top < innerHeight;
    });
    const rowLink = visibleRow?.querySelector('[data-row-link]');
    return {
      url: location.pathname + location.search + location.hash,
      x: scrollX, y: scrollY,
      anchor: rowLink ? {href: rowLink.getAttribute('href'), top: visibleRow.getBoundingClientRect().top} : null,
      details: [...content.querySelectorAll('details')].map(node => node.open),
      tabs: [...content.querySelectorAll('[data-tab][aria-selected="true"]')].map(node => node.id),
      scrolls: [...content.querySelectorAll(scrollSelector)].map(node => [node.scrollLeft, node.scrollTop])
    };
  }
  // Capturing listener runs before HTMX processes the actual detail link.
  document.addEventListener('click', event => {
    if (!scope() || event.defaultPrevented || event.button !== 0 ||
        event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || !(event.target instanceof Element)) return;
    const link = event.target.closest('a[href]');
    if (!link || link.hasAttribute('data-workspace-back') || link.hasAttribute('download') ||
        (link.target && link.target !== '_self')) return;
    const target = localUrl(link.href);
    if (!target || !detail(target.pathname) || target.pathname === location.pathname) return;
    const state = read();
    const returns = state.returns || {};
    delete returns[target.pathname];
    returns[target.pathname] = snapshot();
    const names = Object.keys(returns);
    while (names.length > 32) delete returns[names.shift()];
    state.returns = returns;
    write(state);
  }, true);
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey || !(event.target instanceof Element)) return;
    const arrow = event.target.closest('[data-workspace-back]');
    if (!arrow || !scope()) return;
    const state = read();
    const saved = state.returns?.[location.pathname];
    const target = saved && localUrl(saved.url);
    if (!target || target.pathname === location.pathname) return; // Normal list fallback.
    event.preventDefault();
    delete state.returns[location.pathname];
    state.pending = saved;
    write(state);
    // Fresh GET: current permissions, read indicators and incident status remain authoritative.
    location.replace(target.href);
  });
  function restore() {
    const state = read();
    const saved = state.pending;
    if (!saved) return;
    delete state.pending;
    write(state);
    const target = localUrl(saved.url);
    if (!target || target.href !== location.href || !root()) return;
    const content = root();
    for (const id of saved.tabs || []) {
      const tab = document.getElementById(id);
      if (tab && content.contains(tab) && tab.matches('[data-tab]')) tab.click();
    }
    [...content.querySelectorAll('details')].forEach((node, i) => {
      if (typeof saved.details?.[i] === 'boolean') node.open = saved.details[i];
    });
    const apply = () => {
      if (location.href !== target.href || !content.isConnected) return;
      [...content.querySelectorAll(scrollSelector)].forEach((node, i) => {
        if (saved.scrolls?.[i]) [node.scrollLeft, node.scrollTop] = saved.scrolls[i];
      });
      const link = saved.anchor && [...content.querySelectorAll('[data-row-link]')].find(
        node => node.getAttribute('href') === saved.anchor.href);
      const row = link?.closest('tr');
      const y = row ? scrollY + row.getBoundingClientRect().top - saved.anchor.top : saved.y;
      window.scrollTo({left: saved.x, top: y, behavior: 'instant'});
    };
    requestAnimationFrame(() => requestAnimationFrame(apply));
    if (document.readyState !== 'complete') {
      let interacted = false;
      const cancel = () => { interacted = true; };
      for (const type of ['pointerdown', 'wheel', 'touchstart', 'keydown']) {
        window.addEventListener(type, cancel, {once: true, passive: true});
      }
      window.addEventListener('load', () => { if (!interacted) apply(); }, {once: true});
    }
  }
  document.addEventListener('DOMContentLoaded', restore);
  document.addEventListener('submit', event => {
    if (scope() && event.target instanceof HTMLFormElement &&
        new URL(event.target.action, location.href).pathname === '/logout/') {
      try { sessionStorage.removeItem(key()); } catch { /* optional storage */ }
    }
  }, true);
})();
