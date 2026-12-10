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
  document.addEventListener('DOMContentLoaded', () => {
    const select = document.getElementById('theme-preference');
    if (!select) return;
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
    }).catch(() => {});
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
