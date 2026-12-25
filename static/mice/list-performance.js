/* Volatile, bounded list prefetch. Never use localStorage, sessionStorage or HTTP cache. */
(() => {
  const selector = '#record-results[data-record-results]';
  const memory = new Map();
  const maxBytes = 2 * 1024 * 1024, lifetime = 15000;
  let controller, timer, generation = 0, bytes = 0, paused = false, activeRequest = null;
  let navigation = 0;
  let liveTimer, liveRequest, liveToken = '', liveURL = '', liveDelay = 10000;
  let liveBlockedUntil = 0;
  function stopLive() {
    clearTimeout(liveTimer);
    liveRequest?.abort();
    liveRequest = null;
    liveToken = ''; liveURL = '';
  }
  function liveEligible(root) {
    // Deeper pages are a stable investigation snapshot. Never clear a bulk
    // selection, replace a focused row, or interrupt an editor or filter.
    return root?.isConnected && root.dataset.page === '1' && !document.hidden &&
      !paused && performance.now() >= liveBlockedUntil &&
      !root.querySelector('input[type=checkbox]:checked, [role=status]') &&
      !root.contains(document.activeElement) &&
      !document.querySelector('dialog[open], form[data-live-filter] :focus');
  }
  function scheduleLive(delay = liveDelay) {
    clearTimeout(liveTimer);
    if (!document.hidden && document.querySelector(selector)?.dataset.page === '1')
      liveTimer = setTimeout(pollLive, delay);
  }
  async function pollLive() {
    const root = document.querySelector(selector);
    if (!liveEligible(root) || liveRequest) { scheduleLive(); return; }
    const url = new URL(location.href);
    url.searchParams.delete('cursor');
    const href = location.href, mine = navigation;
    const c = new AbortController();
    liveRequest = c;
    let timedOut = false;
    const timeout = setTimeout(() => { timedOut = true; c.abort(); }, 5000);
    const headers = {'HX-Request':'true', 'HX-Target':'record-results',
      'X-MICE-List-Live':'1', 'X-MICE-Period-Poll':'true'};
    if (liveURL === url.href && liveToken) headers['X-MICE-List-Token'] = liveToken;
    try {
      const response = await fetch(url, {credentials: 'same-origin', cache: 'no-store',
        redirect: 'error', signal: c.signal, headers});
      if (c.signal.aborted || mine !== navigation || href !== location.href ||
          root !== document.querySelector(selector) || !liveEligible(root)) return;
      if (response.status === 204) { liveDelay = 10000; return; }
      if (!response.ok || response.headers.get('HX-Redirect')) throw Error('List unavailable');
      const html = await response.text();
      if (c.signal.aborted || mine !== navigation || href !== location.href ||
          root !== document.querySelector(selector) || !liveEligible(root)) return;
      const parsed = new DOMParser().parseFromString(html, 'text/html');
      const next = parsed.querySelector(selector);
      if (!next || next.dataset.recordResults !== root.dataset.recordResults ||
          next.dataset.page !== '1') throw Error('Invalid list response');
      liveToken = response.headers.get('X-MICE-List-Token') || '';
      liveURL = url.href;
      liveDelay = 10000;
      if (root.querySelector('tbody')?.innerHTML === next.querySelector('tbody')?.innerHTML &&
          root.dataset.pages === next.dataset.pages &&
          root.querySelector('[data-record-pagination]')?.textContent ===
            next.querySelector('[data-record-pagination]')?.textContent) return;
      // Preserve the row currently at the top of the viewport when reading
      // lower in the list. At the top, show newly arrived items immediately.
      const table = root.querySelector('.ui-table-scroll');
      const pos = {left: window.scrollX, top: window.scrollY, tableLeft: table?.scrollLeft || 0,
        tableTop: table?.scrollTop || 0};
      const anchor = [...root.querySelectorAll('tbody [data-row-link]')].find(link =>
        link.getBoundingClientRect().bottom > 120);
      const anchorHref = anchor?.getAttribute('href'), anchorTop = anchor?.getBoundingClientRect().top;
      clear();
      htmx.swap(root, next.outerHTML, {swapStyle: 'outerHTML', swapDelay: 0, settleDelay: 0},
        {afterSettleCallback: () => {
          const updated = document.querySelector(selector);
          const scroller = updated?.querySelector('.ui-table-scroll');
          if (scroller) { scroller.scrollLeft = pos.tableLeft; scroller.scrollTop = pos.tableTop; }
          const same = anchorHref && [...(updated?.querySelectorAll('tbody [data-row-link]') || [])]
            .find(link => link.getAttribute('href') === anchorHref);
          const adjustment = same && pos.top > 160 ? same.getBoundingClientRect().top - anchorTop : 0;
          window.scrollTo(pos.left, pos.top + adjustment);
        }});
    } catch {
      if (!c.signal.aborted) liveDelay = Math.min(60000, liveDelay * 2);
    } finally {
      clearTimeout(timeout);
      if (liveRequest === c) {
        if (timedOut) liveDelay = Math.min(60000, liveDelay * 2);
        liveRequest = null;
        scheduleLive();
      }
    }
  }
  function clear() { memory.clear(); bytes = 0; }
  function stop() { generation++; clearTimeout(timer); controller?.abort(); controller = null; }
  function invalidate() {
    navigation++;
    stopLive();
    activeRequest?.abort();
    activeRequest = null;
    paused = false;
    stop();
  }
  function requestURL(config) {
    const url = new URL(config.path || location.href, location.href);
    // HTMX wraps repeated parameters in a proxy whose iterator mutates the
    // request. Read the underlying FormData so multiselects stay intact.
    const query = new URLSearchParams(config.formData).toString();
    if (query) url.search = query;
    return url;
  }
  function key(value) {
    const url = new URL(value, location.href);
    url.searchParams.delete('cursor');
    url.searchParams.sort();
    return url.pathname + '?' + url.searchParams.toString();
  }
  function get(url) {
    const k = key(url), entry = memory.get(k);
    if (entry && performance.now() - entry.at < lifetime) return entry;
    if (entry) { bytes -= entry.size; memory.delete(k); }
    return null;
  }
  function put(url, html, token) {
    const k = key(url), size = html.length * 2;
    if (!token || size > maxBytes) return;
    if (memory.has(k)) { bytes -= memory.get(k).size; memory.delete(k); }
    while (memory.size >= 7 || bytes + size > maxBytes) {
      const first = memory.keys().next().value;
      bytes -= memory.get(first).size; memory.delete(first);
    }
    memory.set(k, {html, token, size, at: performance.now()}); bytes += size;
  }
  function setup() {
    const root = document.querySelector(selector);
    if (!root) { stop(); clear(); return; }
    const form = root.closest('section')?.querySelector('form[data-live-filter]');
    if (form) {
      form.setAttribute('hx-target', '#record-results');
      form.setAttribute('hx-select', '#record-results');
      form.setAttribute('hx-push-url', 'true');
      if (!form.querySelector('[data-list-search-status]')) {
        const status = document.createElement('span');
        status.dataset.listSearchStatus = '';
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        status.className = 'muted';
        const search = form.querySelector('input[name=q]');
        if (search?.parentElement) search.parentElement.append(status);
        else form.append(status);
      }
      htmx.process(form);
    }
    root.querySelectorAll('[data-record-pagination] a[href]').forEach(link => {
      link.setAttribute('hx-target', '#record-results');
      link.setAttribute('hx-select', '#record-results');
      link.setAttribute('hx-sync', '#mice-content:replace');
      link.setAttribute('hx-push-url', 'true');
      htmx.process(link);
    });
  }
  function status(text) {
    const el = document.querySelector('[data-list-search-status]');
    if (el) el.textContent = text;
    const root = document.querySelector(selector);
    if (root) root.setAttribute('aria-busy', text === 'Поиск…' || text === 'Загрузка…' ? 'true' : 'false');
  }
  function schedule() {
    stop();
    const root = document.querySelector(selector);
    if (!root || root.dataset.prefetch !== "true" || document.hidden || paused || navigator.connection?.saveData) return;
    const link = root.querySelector('[data-record-pagination] a[href]');
    const page = Number(root.dataset.page), last = Number(root.dataset.pages);
    if (!link || !Number.isInteger(page) || !Number.isInteger(last)) return;
    const previous = Math.min(4, Math.max(0, Number(root.dataset.previous) || 0));
    const next = Math.min(6, Math.max(0, Number(root.dataset.next) || 0));
    const offsets = [];
    for (let i = 1; i <= Math.max(previous, next); i++) {
      if (i <= next) offsets.push(i);
      if (i <= previous) offsets.push(-i);
    }
    const urls = offsets.map(delta => page + delta)
      .filter(n => n >= 1 && n <= last).map(n => {
        const url = new URL(link.href); url.searchParams.set('page', n);
        if (n !== Number(new URL(link.href).searchParams.get('page'))) url.searchParams.delete('cursor');
        return url;
      });
    const mine = generation;
    timer = setTimeout(async () => {
      for (const url of urls) {
        if (mine !== generation || document.hidden || paused) return;
        if (get(url)) continue;
        const c = new AbortController(); controller = c;
        const start = performance.now(), deadline = setTimeout(() => c.abort(), 1500);
        try {
          const r = await fetch(url, {credentials: 'same-origin', cache: 'no-store',
            redirect: 'error', signal: c.signal, headers: {'HX-Request':'true',
              'HX-Target':'record-results', 'X-MICE-Prefetch':'1', 'X-MICE-Period-Poll':'true'}});
          if (!r.ok || r.headers.get('HX-Redirect') || mine !== generation) return;
          const token = r.headers.get('X-MICE-List-Token');
          if (!token) return;
          const html = await r.text();
          if (mine !== generation || c.signal.aborted) return;
          if (!html.includes('id="record-results"')) return;
          put(url, html, token);
          // One speculative request at a time; stop when the server is busy.
          if (performance.now() - start > 450) return;
        } catch { return; }
        finally { clearTimeout(deadline); if (controller === c) controller = null; }
      }
    }, 350);
  }
  document.addEventListener('htmx:configRequest', e => {
    const d = e.detail;
    if (d.target?.id !== 'record-results' || d.verb !== 'get') return;
    const entry = get(requestURL(d));
    if (entry) d.headers['X-MICE-List-Token'] = entry.token;
  });
  document.addEventListener('htmx:beforeRequest', e => {
    const d = e.detail;
    if (d.target?.id === 'record-results') {
      stop(); stopLive(); paused = true; activeRequest = d.xhr;
      d.xhr.miceListNavigation = ++navigation;
      d.xhr.miceListURL = requestURL(d.requestConfig);
      status(d.elt.matches('form') ? 'Поиск…' : 'Загрузка…');
      d.xhr.miceListEntry = get(d.xhr.miceListURL);
    } else if (d.target?.id === 'mice-content' || d.requestConfig?.verb !== 'get') {
      invalidate(); clear();
    }
  });
  document.addEventListener('htmx:beforeSwap', e => {
    const d = e.detail;
    if (d.target?.id !== 'record-results' || e.defaultPrevented) return;
    if (d.xhr !== activeRequest || d.xhr.miceListNavigation !== navigation) {
      d.shouldSwap = false; e.preventDefault(); return;
    }
    if (d.xhr.status === 200 && !d.xhr.getResponseHeader('HX-Redirect')) {
      put(d.xhr.miceListURL, d.serverResponse, d.xhr.getResponseHeader('X-MICE-List-Token'));
    }
    if (d.xhr.status === 204 && d.xhr.getResponseHeader('X-MICE-List-Cache') === 'validated') {
      const entry = d.xhr.miceListEntry;
      if (!entry || entry.token !== d.xhr.getResponseHeader('X-MICE-List-Token')) {
        d.shouldSwap = false; return;
      }
      d.serverResponse = entry.html; d.shouldSwap = true; d.isError = false;
    }
  });
  document.addEventListener('htmx:afterRequest', e => {
    if (e.detail.target?.id !== 'record-results' || e.detail.xhr !== activeRequest) return;
    paused = false; activeRequest = null;
    status(e.detail.successful ? '' : 'Не удалось загрузить. Повторите поиск.');
    if (e.detail.successful) schedule();
    scheduleLive();
  });
  document.addEventListener('input', e => {
    if (e.target.closest('form[data-live-filter]') && document.querySelector(selector)) {
      invalidate(); liveBlockedUntil = performance.now() + 1000; status('Поиск…'); scheduleLive();
    }
  });
  document.addEventListener('change', e => {
    if (e.target.closest('form[data-live-filter]') && document.querySelector(selector)) { invalidate(); liveBlockedUntil = performance.now() + 1000; scheduleLive(); }
  });
  document.addEventListener('htmx:afterSettle', () => { setup(); if (!paused) schedule(); scheduleLive(); });
  document.addEventListener('DOMContentLoaded', () => { setup(); schedule(); scheduleLive(); });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { invalidate(); clear(); } else { schedule(); scheduleLive(); }
  });
  window.addEventListener('pagehide', () => { invalidate(); clear(); });
  window.addEventListener('popstate', () => { invalidate(); clear(); scheduleLive(); });
  document.addEventListener('htmx:historyRestore', () => { setup(); scheduleLive(); });
})();
