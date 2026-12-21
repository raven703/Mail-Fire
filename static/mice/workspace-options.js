(() => {
  const user = document.documentElement.dataset.uiUser;
  if (!user) return;
  function read(key) {
    return window.micePreferences.get(key);
  }
  function save(key, value) {
    window.micePreferences.set(key, value);
  }
  const paths = ['/incidents/', '/messages/'];
  const dateKeys = ['range','start','end','start_offset','end_offset'];
  const allowed = new Set([...dateKeys, 'q','category','policy','policy_exact','direction','sender',
    'recipient','assignee','source','status','severity','attachments','incidents','mime',
    'view','order','sort','page_size']);
  const remembered = () => read('remember') === '1';
  const storageKey = path => 'mice.list-filters.v1.' + user + path;
  const contextual = params => ['scope','message_id','contact','peer','ueba_profile','profile','id','export']
    .some(key => params.has(key));
  function clear(path) {
    try { localStorage.removeItem(storageKey(path)); } catch (_) {}
  }
  function filters(params) {
    const result = new URLSearchParams();
    for (const [key, value] of params) if (allowed.has(key)) result.append(key, value);
    return result;
  }
  function saved(path) {
    if (!remembered()) return '';
    try { return filters(new URLSearchParams(localStorage.getItem(storageKey(path)) || '')).toString(); }
    catch (_) { return ''; }
  }
  function record(url) {
    if (!remembered() || contextual(url.searchParams)) return;
    const value = filters(url.searchParams).toString();
    if (!value) return clear(url.pathname);
    try { localStorage.setItem(storageKey(url.pathname), value); } catch (_) {}
  }

  const navigation = '.mice-navigation a[href],.breadcrumbs a[href]';
  function restore(link) {
    if (link.origin !== location.origin || !paths.includes(link.pathname)) return;
    // The global period supplies the fallback URL. Never combine two date ranges.
    const base = link.dataset.periodHref || link.pathname;
    if (!link.dataset.periodHref && link.search && link.href !== link.dataset.restoredHref) return;
    const query = saved(link.pathname);
    link.href = query ? link.pathname + '?' + query : base;
    link.dataset.restoredHref = link.href;
  }
  function refreshLinks() {
    document.querySelectorAll(navigation).forEach(restore);
  }
  document.addEventListener('click', event => {
    const link = event.target.closest(navigation);
    if (link) restore(link);
  }, true);
  // Boosted anchors capture their initial href. Correct the actual request before
  // list-performance looks up its validation token, including for changed tabs.
  document.addEventListener('htmx:configRequest', event => {
    const d = event.detail, link = d.elt;
    if (d.verb !== 'get' || !d.boosted || !link.matches('a[href]') || !paths.includes(link.pathname)
        || link.origin !== location.origin) return;
    if (link.matches(navigation)) restore(link);
    d.path = link.pathname + link.search + link.hash;
  }, true);

  // A results-only swap leaves the period form and the message tabs in place.
  function syncControls(url) {
    const params = new URLSearchParams(url.search);
    for (const key of ['page', 'cursor', 'export']) params.delete(key);
    const period = document.querySelector('[data-global-period]');
    if (period) {
      period.querySelectorAll('[data-period-filter]').forEach(node => node.remove());
      for (const [key, value] of params) {
        if (dateKeys.includes(key)) continue;
        const input = document.createElement('input');
        input.type = 'hidden';
        input.dataset.periodFilter = '';
        input.name = key;
        input.value = value;
        period.append(input);
      }
    }
    if (url.pathname === '/messages/') {
      document.querySelectorAll('#mice-content .tabs a[href]').forEach(link => {
        const view = new URL(link.href).searchParams.get('view');
        if (!view || link.pathname !== url.pathname) return;
        params.set('view', view);
        link.search = params.toString();
      });
    }
  }
  document.addEventListener('htmx:afterSwap', event => {
    const {target, requestConfig, xhr} = event.detail;
    if (!['mice-content','record-results'].includes(target?.id) || requestConfig?.verb !== 'get'
        || ![200, 204].includes(xhr.status) || !paths.includes(location.pathname)) return;
    // HTMX pushes history before swapping. Only persist an applied user action,
    // never an initial render, ordinary navigation, pagination or a late settle.
    const url = new URL(location.href);
    if (target.id === 'record-results') syncControls(url);
    const source = requestConfig.elt;
    if (source.matches('form[data-live-filter],form[data-global-period],[data-date-sort],.tabs a[href*="view="]')) {
      record(url);
    } else if (source.matches('a[data-reset-filters]') && !contextual(url.searchParams)) {
      clear(url.pathname);
    }
    refreshLinks();
  });
  function breadcrumbs() {
    const title = document.querySelector('[data-workspace-title]');
    if (!title) return;
    const nav = document.querySelector('.mice-navigation a[aria-current="page"]');
    const heading = document.querySelector('#mice-content h1, #mice-content .settings-panel h2');
    const label = nav?.querySelector('.nav-label')?.textContent.trim();
    const current = document.querySelector('.record-heading-meta strong')?.textContent.trim() ||
      (location.pathname.startsWith('/messages/') && location.pathname !== '/messages/' ?
        'Карточка письма' : heading?.firstChild?.textContent.trim());
    title.parentNode.querySelectorAll('[data-parent-crumb]').forEach(n => n.remove());
    if (label && nav.pathname !== location.pathname) {
      const parent = document.createElement('a'), divider = document.createElement('span');
      parent.dataset.parentCrumb = divider.dataset.parentCrumb = '';
      parent.href = nav.pathname;
      parent.textContent = label;
      divider.textContent = '/';
      title.before(parent, divider);
      title.textContent = current && current !== label ? current :
        document.querySelector('#mice-content h2')?.textContent.trim() || 'Карточка';
      window.htmx?.process(parent);
    } else if (label || current) title.textContent = label || current;
  }
  function init() {
    breadcrumbs();
    refreshLinks();
    document.querySelectorAll('[data-option]').forEach(field => {
      const key = field.dataset.option;
      if (key === 'minutes') field.value = read(key) || '5';
      else field.checked = read(key) === '1';
    });
  }
  document.addEventListener('change', e => {
    const field = e.target, key = field.dataset?.option;
    if (!key) return;
    if (key === 'minutes' && (!field.value || !field.checkValidity())) {
      field.value = read(key) || '5';
      return;
    }
    save(key, key === 'minutes' ? field.value : Number(field.checked));
    if (key === 'remember') {
      if (!field.checked) paths.forEach(clear);
      refreshLinks();
    }
    document.dispatchEvent(new Event('mice:preferences'));
  });
  const initialURL = location.href;
  document.addEventListener('mice:preferences-loaded', () => {
    if (read('remember') === '0') paths.forEach(clear);
    if (location.href === initialURL && paths.includes(location.pathname) && !location.search) {
      const query = saved(location.pathname);
      if (query) location.replace(location.pathname + '?' + query + location.hash);
    }
    init();
  });
  let loaded = false;
  window.micePreferences.ready.then(() => { loaded = true; });
  document.addEventListener('htmx:afterSettle', event => {
    if (loaded && ['mice-content','record-results'].includes(event.detail.target?.id)) init();
    else if (event.detail.target?.id !== 'my-work-count') {
      breadcrumbs();
      refreshLinks();
    }
  });
})();
