(() => {
  const themes = ['system', 'light', 'dark'];
  const scales = ['90', '100', '110', '120', '130'];
  const fontKey = 'mice.font-scale.' + (document.documentElement.dataset.uiUser || 'anonymous');
  let fontScale = '100';
  try {
    const saved = localStorage.getItem(fontKey);
    if (scales.includes(saved)) fontScale = saved;
  } catch (_) {}
  function setFont(value) {
    value = String(value);
    if (!scales.includes(value)) return;
    fontScale = value;
    document.documentElement.dataset.fontScale = value;
    document.querySelectorAll('[data-font-scale-setting]').forEach(node => node.value = value);
    try { localStorage.setItem(fontKey, value); } catch (_) {}
  }
  setFont(fontScale);
  let preference = 'system';
  try {
    const value = localStorage.getItem('mice.theme');
    if (themes.includes(value)) preference = value;
  } catch (_) {}
  const media = window.matchMedia('(prefers-color-scheme: dark)');
  function apply() {
    document.documentElement.dataset.theme = preference === 'system' ? (media.matches ? 'dark' : 'light') : preference;
  }
  apply();
  media.addEventListener('change', apply);
  const user = document.documentElement.dataset.uiUser;
  const workspacePrefix = 'mice.options.' + user + '.';
  let workspace = {}, dirty = {}, saveTimer, workspaceURL, csrfToken, saving = false;
  let readyResolve;
  const ready = new Promise(resolve => { readyResolve = resolve; });
  function profileOptions(options) {
    const result = {...options};
    delete result['/messages/'];
    delete result['/incidents/'];
    return result;
  }
  function cacheWorkspace() {
    try { localStorage.setItem(workspacePrefix + 'cache', JSON.stringify(workspace)); } catch (_) {}
  }
  try { workspace = profileOptions(JSON.parse(localStorage.getItem(workspacePrefix + 'cache') || '{}')); } catch (_) {}
  async function flushWorkspace() {
    clearTimeout(saveTimer);
    if (saving || !workspaceURL || !Object.keys(dirty).length) return;
    const changes = dirty;
    dirty = {};
    saving = true;
    try {
      const response = await fetch(workspaceURL, {method: 'POST', keepalive: true,
        headers: {'X-CSRFToken': csrfToken}, body: new URLSearchParams({workspace: JSON.stringify(changes)})});
      if (response.status === 400) {
        // Retrying an invalid batch would also block subsequent preference changes.
        const status = document.getElementById('workspace-status');
        if (status) status.textContent = 'Сервер отклонил настройки рабочего места. Изменения не сохранены.';
        return;
      }
      if (!response.ok) throw new Error('preferences');
    } catch (_) {
      dirty = {...changes, ...dirty};
      const status = document.getElementById('workspace-status');
      if (status) status.textContent = 'Не удалось сохранить настройки в профиле.';
    } finally {
      saving = false;
      clearTimeout(saveTimer);
      if (Object.keys(dirty).length) saveTimer = setTimeout(flushWorkspace, 3000);
    }
  }
  window.micePreferences = {
    ready,
    get(key) { return workspace[key] === undefined ? null : workspace[key]; },
    set(key, value) {
      value = value === null ? null : String(value);
      if (workspace[key] === value) return;
      workspace[key] = dirty[key] = value;
      cacheWorkspace();
      clearTimeout(saveTimer);
      saveTimer = setTimeout(flushWorkspace, 600);
    }
  };
  window.addEventListener('pagehide', flushWorkspace);
  document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('theme-preference');
    if (!select) return;
    workspaceURL = select.dataset.url;
    csrfToken = document.querySelector('.user-menu [name=csrfmiddlewaretoken]').value;
    let changed = false, fontChanged = false;
    let pending = Promise.resolve();
    const set = value => {
      if (!themes.includes(value)) return;
      select.value = preference = value;
      try { localStorage.setItem('mice.theme', value); } catch (_) {}
      apply();
    };
    const save = value => {
      changed = true;
      set(value);
      const csrf = document.querySelector('.user-menu [name=csrfmiddlewaretoken]').value;
      pending = pending.then(() => fetch(select.dataset.url, {
        method: 'POST', headers: {'X-CSRFToken': csrf}, body: new URLSearchParams({theme: value}),
      })).then(response => {
        if (!response.ok) throw new Error();
      }).catch(() => {
        document.getElementById('workspace-status').textContent = 'Не удалось сохранить тему в профиле.';
      });
    };
    select.value = preference;
    select.addEventListener('change', () => save(select.value));
    document.querySelector('[data-theme-toggle]').addEventListener('click', () => save(
      document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'
    ));
    const saveFont = value => {
      if (!scales.includes(value)) return;
      fontChanged = true;
      setFont(value);
      const status = text => document.querySelectorAll('[data-font-scale-status]').forEach(node => node.textContent = text);
      status('Сохранение…');
      const csrf = document.querySelector('.user-menu [name=csrfmiddlewaretoken]').value;
      pending = pending.then(() => fetch(select.dataset.url, {
        method: 'POST', headers: {'X-CSRFToken': csrf}, body: new URLSearchParams({font_scale: value}),
      })).then(response => {
        if (!response.ok) throw new Error();
        status('Сохранено');
      }).catch(() => status('Не удалось сохранить размер шрифта в профиле.'));
    };
    document.addEventListener('change', event => {
      if (event.target.matches('[data-font-scale-setting]')) saveFont(event.target.value);
    });
    document.addEventListener('click', event => {
      if (event.target.closest('[data-font-scale-reset]')) saveFont('100');
    });
    document.addEventListener('htmx:afterSettle', () => setFont(fontScale));
    fetch(select.dataset.url, {cache: 'no-store'}).then(response => response.json()).then(data => {
      if (!changed) set(data.theme);
      if (!fontChanged) setFont(data.font_scale);
      workspace = {...profileOptions(data.workspace), ...dirty};
      // Import previous browser-only options once; the server wins thereafter.
      if (!data.workspace || !Object.keys(data.workspace).length) {
        try {
          for (const key of ['remember','mouse','minutes']) {
            const value = localStorage.getItem(workspacePrefix + key);
            if (['remember', 'mouse'].includes(key) && !['0', '1'].includes(value)) continue;
            if (key === 'minutes' && (!/^\d+$/.test(value) || Number(value) < 1 || Number(value) > 120)) continue;
            if (value !== null && workspace[key] === undefined) window.micePreferences.set(key, value);
          }
          const oldPrefix = 'mice.table-widths.v2.' + user + '.';
          for (let i=0;i<localStorage.length;i++) {
            const key = localStorage.key(i);
            if (!key?.startsWith(oldPrefix)) continue;
            const layout = key.slice(oldPrefix.length);
            // Older widths (e.g. aligned-20261213) have incompatible column positions.
            if (layout.startsWith('messages.layout3.') || layout.startsWith('incidents.layout3.')) {
              window.micePreferences.set('table.' + layout, localStorage.getItem(key));
            }
          }
        } catch (_) {}
      }
      cacheWorkspace();
    }).catch(() => {}).finally(() => {
      readyResolve();
      document.dispatchEvent(new Event('mice:preferences-loaded'));
      document.dispatchEvent(new Event('mice:preferences'));
    });
    const health = document.querySelector('[data-system-health]');
    const check = async () => {
      if (document.hidden) return;
      let ok = false;
      try { ok = (await fetch(health.dataset.systemHealth, {cache: 'no-store'})).ok; } catch (_) {}
      health.firstElementChild.className = 'health-dot ' + (ok ? 'ok' : 'error');
      health.title = ok ? 'API и PostgreSQL доступны' : 'Проверить состояние системы';
    };
    check();
    setInterval(check, 15000);
  });
})();
