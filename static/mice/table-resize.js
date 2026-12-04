/* Per-account table column widths: persisted in the existing MICE preferences API. */
(() => {
  const selector = 'table[data-resizable-table]';
  const account = () => document.querySelector('#mice-content')?.dataset.workspaceUser;
  const endpoint = () => document.querySelector('#mice-content')?.dataset.preferencesUrl;
  const cacheKey = (user, table) => 'mice.table-widths.v1.' + user + '.' + table;
  const clamp = value => Math.max(70, Math.min(1600, Math.round(value)));
  const layouts = new Map();
  const dirty = new Set();
  let currentUser = null;
  let loaded = false;
  let saving = Promise.resolve();

  const notice = message => {
    const status = document.getElementById('workspace-status');
    if (status) status.textContent = message;
  };
  function localWidths(user, key) {
    try { return JSON.parse(localStorage.getItem(cacheKey(user, key)) || '{}'); } catch (_) { return {}; }
  }
  function cacheWidths(user, key, widths) {
    try { localStorage.setItem(cacheKey(user, key), JSON.stringify(widths)); } catch (_) {}
  }
  function cleanWidths(widths) {
    if (!widths || typeof widths !== 'object' || Array.isArray(widths)) return {};
    return Object.fromEntries(Object.entries(widths)
      .filter(([k, v]) => /^c\d+-n\d+$/.test(k) && Number.isInteger(v) && v >= 70 && v <= 1600));
  }
  function apply(table, widths) {
    const cols = Array.from(table.querySelectorAll(':scope > colgroup > col'));
    if (!cols.length) return;
    let total = 0;
    for (const [index, col] of cols.entries()) {
      const key = 'c' + index + '-n' + cols.length;
      const width = widths[key] ?? Number(col.dataset.defaultWidth);
      col.style.width = width + 'px';
      total += width;
    }
    table.style.width = Math.max(total, table.parentElement.clientWidth) + 'px';
  }
  function read(table) {
    const cols = Array.from(table.querySelectorAll(':scope > colgroup > col'));
    return Object.fromEntries(cols.map((col, index) => [
      'c' + index + '-n' + cols.length, clamp(parseFloat(col.style.width) || Number(col.dataset.defaultWidth))
    ]));
  }
  function save(key, widths) {
    const user = account();
    if (!user || !endpoint()) return;
    const url = endpoint();
    const token = document.querySelector('.user-menu [name=csrfmiddlewaretoken]')?.value;
    if (!token) { notice('Не удалось сохранить ширину столбцов: отсутствует CSRF-токен.'); return; }
    cacheWidths(user, key, widths);
    dirty.add(key);
    saving = saving.catch(() => {}).then(async () => {
      const response = await fetch(url, {
        method: 'POST', credentials: 'same-origin',
        headers: {'X-CSRFToken': token, 'Content-Type': 'application/x-www-form-urlencoded'},
        body: new URLSearchParams({table: key, widths: JSON.stringify(widths)}),
      });
      if (!response.ok) throw new Error('Failed to store table widths');
    }).catch(() => notice('Не удалось сохранить ширину столбцов в профиле. Повторите изменение.'));
  }
  function setup(table) {
    if (table.dataset.resizeReady) return;
    const user = account();
    if (!user) return;
    const key = table.dataset.resizableTable;
    if (!['incidents', 'messages'].includes(key)) return;
    const headers = Array.from(table.querySelectorAll('thead tr:first-child > th'));
    if (headers.length < 2) return;
    table.dataset.resizeReady = '1';
    const measured = headers.map(th => clamp(th.getBoundingClientRect().width || 120));
    const colgroup = document.createElement('colgroup');
    measured.forEach(width => {
      const col = document.createElement('col');
      col.dataset.defaultWidth = width;
      colgroup.append(col);
    });
    table.prepend(colgroup);
    table.classList.add('ui-table-resizable');
    const baseline = Object.fromEntries(measured.map((w, index) => ['c' + index + '-n' + measured.length, w]));
    layouts.set(key, baseline);
    apply(table, { ...baseline, ...localWidths(user, key) });
    const holder = table.closest('.ui-table-scroll');
    if (holder && !holder.previousElementSibling?.matches('[data-width-reset]')) {
      const controls = document.createElement('div');
      controls.className = 'table-width-controls';
      const text = document.createElement('span');
      text.textContent = 'Потяните границу заголовка, чтобы изменить ширину столбца';
      const reset = document.createElement('button');
      reset.type = 'button';
      reset.className = 'action-button';
      reset.dataset.widthReset = key;
      reset.textContent = 'Сбросить ширину';
      controls.append(text, reset);
      holder.before(controls);
      reset.addEventListener('click', () => {
        apply(table, baseline);
        save(key, {});
      });
    }
    headers.forEach((th, index) => {
      if (th.querySelector('.table-resize-handle')) return;
      th.classList.add('table-resizable-heading');
      const handle = document.createElement('span');
      handle.className = 'table-resize-handle';
      handle.setAttribute('role', 'separator');
      handle.setAttribute('aria-orientation', 'vertical');
      handle.setAttribute('aria-label', 'Изменить ширину: ' + (th.textContent.trim() || 'Столбец ' + (index + 1)));
      handle.tabIndex = 0;
      th.append(handle);
      const change = delta => {
        const col = colgroup.children[index];
        const width = clamp((parseFloat(col.style.width) || measured[index]) + delta);
        const widths = read(table);
        widths['c' + index + '-n' + measured.length] = width;
        apply(table, widths);
      };
      handle.addEventListener('pointerdown', event => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.stopPropagation();
        const startX = event.clientX;
        const initial = parseFloat(colgroup.children[index].style.width) || measured[index];
        handle.setPointerCapture(event.pointerId);
        document.body.classList.add('table-column-resizing');
        const move = e => {
          if (e.pointerId !== event.pointerId) return;
          const widths = read(table);
          widths['c' + index + '-n' + measured.length] = clamp(initial + e.clientX - startX);
          apply(table, widths);
        };
        const finish = e => {
          if (e.pointerId !== event.pointerId) return;
          handle.removeEventListener('pointermove', move);
          handle.removeEventListener('pointerup', finish);
          handle.removeEventListener('pointercancel', cancel);
          document.body.classList.remove('table-column-resizing');
          save(key, read(table));
        };
        const cancel = e => {
          if (e.pointerId !== event.pointerId) return;
          handle.removeEventListener('pointermove', move);
          handle.removeEventListener('pointerup', finish);
          handle.removeEventListener('pointercancel', cancel);
          document.body.classList.remove('table-column-resizing');
        };
        handle.addEventListener('pointermove', move);
        handle.addEventListener('pointerup', finish);
        handle.addEventListener('pointercancel', cancel);
      });
      handle.addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); });
      handle.addEventListener('keydown', e => {
        if (!['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
        e.preventDefault(); e.stopPropagation();
        change((e.key === 'ArrowRight' ? 1 : -1) * (e.shiftKey ? 30 : 10));
        save(key, read(table));
      });
    });
  }
  function initialize() {
    const user = account();
    if (user !== currentUser) {
      currentUser = user;
      loaded = false;
      dirty.clear();
      if (user && endpoint()) {
        const url = endpoint();
        fetch(url, {credentials: 'same-origin', cache: 'no-store'})
          .then(r => { if (!r.ok) throw new Error(); return r.json(); })
          .then(data => {
            if (account() !== user) return;
            loaded = true;
            for (const key of ['incidents', 'messages']) {
              if (dirty.has(key)) continue;
              const saved = cleanWidths(data.table_widths?.[key]);
              cacheWidths(user, key, saved);
              document.querySelectorAll(selector).forEach(table => {
                if (table.dataset.resizableTable === key && table.dataset.resizeReady) {
                  apply(table, {...(layouts.get(key) || {}), ...saved});
                }
              });
            }
          }).catch(() => notice('Не удалось загрузить сохранённую ширину столбцов.'));
      }
    }
    document.querySelectorAll(selector).forEach(setup);
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
})();
