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
  function record() {
    if (!remembered() || !paths.includes(location.pathname)) return;
    const params = new URLSearchParams(location.search);
    if (['scope','message_id','contact','peer','ueba_profile','profile'].some(k => params.has(k))) return;
    const saved = new URLSearchParams();
    for (const [k,v] of params) if (allowed.has(k)) saved.append(k,v);
    save(location.pathname, saved.toString());
  }
  function restore(link) {
    if (!paths.includes(link.pathname)) return;
    if (link.dataset?.rememberedHref === link.href) {
      link.href = link.dataset.originalHref;
    }
    const explicit = new URL(link.href).searchParams;
    // Context links and explicitly supplied filters must not inherit saved state.
    if ([...explicit.keys()].some(key => !dateKeys.includes(key))) return;
    if (link.dataset) link.dataset.originalHref = link.href;
    const saved = new URLSearchParams(read(link.pathname) || '');

    const params = new URLSearchParams();
    for (const [k,v] of new URL(link.href).searchParams) if (dateKeys.includes(k)) params.append(k,v);
    for (const key of new Set(remembered() ? saved.keys() : [])) {
      if (!allowed.has(key)) continue;
      params.delete(key);
      saved.getAll(key).forEach(v => params.append(key,v));
    }
    link.search = params.toString();
    if (link.dataset) link.dataset.rememberedHref = link.href;
  }
  document.addEventListener('click', e => {
    const link = e.target.closest('a[href]');
    if (!link) return;
    if (link.closest('.mice-navigation,.breadcrumbs')) restore(link);
    if (link.closest('form[data-live-filter]') && paths.includes(link.pathname)
        && link.textContent.trim() === 'Сбросить фильтры'
        && !new URL(link.href).searchParams.has('scope') && !new URL(link.href).searchParams.has('message_id')) save(link.pathname, null);
  }, true);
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
    record();
    breadcrumbs();
    document.querySelectorAll('.mice-navigation a[href],.breadcrumbs a[href]').forEach(restore);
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
    if (key === 'remember' && !field.checked) paths.forEach(path => save(path, null));
    if (key === 'remember') {
      if (field.checked) record();
      document.querySelectorAll('.mice-navigation a[href],.breadcrumbs a[href]').forEach(restore);
    }
    document.dispatchEvent(new Event('mice:preferences'));
  });
  document.addEventListener('mice:preferences-loaded', init);
  let loaded = false;
  window.micePreferences.ready.then(() => { loaded = true; });
  document.addEventListener('htmx:afterSettle', event => {
    if (loaded && ['mice-content','record-results'].includes(event.detail.target?.id)) init();
    else if (event.detail.target?.id !== 'my-work-count') breadcrumbs();
  });
})();
