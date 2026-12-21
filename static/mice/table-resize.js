/* Resizable columns on messages/incidents. Preferences stay in this browser,
   scoped to the logged-in user and table; no server or database writes. */
(() => {
  const selector = 'table[data-resizable-table]';
  const userId = () => document.querySelector('#mice-content')?.dataset.workspaceUser;
  const keyFor = (user, table) => 'mice.table-widths.v2.' + user + '.' + table;
  const clamp = value => Math.max(70, Math.min(1600, Math.round(value)));

  function savedWidths(user, key) {
    try {
      const value = JSON.parse(localStorage.getItem(keyFor(user, key)) || '{}');
      if (!value || Array.isArray(value) || typeof value !== 'object') return {};
      return Object.fromEntries(Object.entries(value).filter(([name, width]) =>
        /^c\d+-n\d+$/.test(name) && Number.isInteger(width) && width >= 70 && width <= 1600));
    } catch (_) { return {}; }
  }
  function persist(table, user, key) {
    const cols = Array.from(table.querySelectorAll(':scope > colgroup > col'));
    const widths = Object.fromEntries(cols.map((col, i) => [
      'c' + col.dataset.column + '-n' + cols.length, clamp(parseFloat(col.style.width))
    ]));
    try { localStorage.setItem(keyFor(user, key), JSON.stringify(widths)); } catch (_) {}
  }
  function apply(table, widths) {
    const cols = Array.from(table.querySelectorAll(':scope > colgroup > col'));
    let total = 0;
    cols.forEach((col, i) => {
      const k = 'c' + col.dataset.column + '-n' + cols.length;
      const width = col.dataset.fixed ? 40 : widths[k] ?? Number(col.dataset.defaultWidth);
      col.style.width = width + 'px';
      total += width;
    });
    table.style.width = Math.max(total, table.parentElement.clientWidth) + 'px';
  }
  function initialize() {
    const user = userId();
    if (!user) return;
    document.querySelectorAll(selector).forEach(table => {
      if (table.dataset.resizeReady) return;
      const name = table.dataset.resizableTable;
      if (!['incidents', 'messages'].includes(name)) return;
      const headings = [...table.querySelectorAll('thead tr:first-child > th')];
      if (headings.length < 2) return;

      table.dataset.resizeReady = '1';
      const original = headings.map(th => clamp(th.getBoundingClientRect().width || 120));
      const group = document.createElement('colgroup');
      for (const [index, width] of original.entries()) {
        const col = document.createElement('col');
        col.dataset.defaultWidth = width;
        col.dataset.column = index;
        if (headings[index].matches('.incident-select-column')) col.dataset.fixed = '1';
        group.append(col);
      }
      table.prepend(group);
      table.classList.add('ui-table-resizable');
      const first = group.firstChild.dataset.fixed ? 1 : 0;
      const storageName = name + '.layout3.' + first + '.' + headings.length;
      const orderKey = keyFor(user, storageName) + '.order';
      const originalOrder = headings.map((_, i) => i);
      const rows = [...table.rows].filter(row => row.cells.length === headings.length)
        .map(row => [row, [...row.cells]]);
      const columns = [...group.children];
      let order = originalOrder.slice();
      function arrange(next) {
        if (!Array.isArray(next) || next.length !== headings.length ||
            !originalOrder.every(i => next.includes(i)) || (first && next[0] !== 0)) return;
        order = next;
        group.append(...order.map(i => columns[i]));
        for (const [row, cells] of rows) row.append(...order.map(i => cells[i]));
      }
      try { arrange(JSON.parse(localStorage.getItem(orderKey))); } catch (_) {}
      let dragging = null;
      const reset = document.createElement('button');
      reset.type = 'button';
      reset.textContent = 'Сбросить колонки';
      table.parentElement.after(reset);
      reset.addEventListener('click', () => {
        arrange(originalOrder.slice());
        apply(table, {});
        try {
          localStorage.removeItem(orderKey);
          localStorage.removeItem(keyFor(user, storageName));
        } catch (_) {}
      });
      apply(table, savedWidths(user, storageName));

      headings.forEach((th, index) => {
        if (index < first) return;
        th.draggable = true;
        th.querySelectorAll('a').forEach(link => link.draggable = false);
        th.addEventListener('dragstart', e => {
          dragging = index;
          e.dataTransfer.effectAllowed = 'move';
          e.dataTransfer.setData('text/plain', th.textContent.trim());
        });
        th.addEventListener('dragover', e => {
          if (dragging === null) return;
          e.preventDefault();
          th.classList.add('column-target');
        });
        th.addEventListener('dragleave', () => th.classList.remove('column-target'));
        th.addEventListener('dragend', () => {
          dragging = null;
          headings.forEach(h => h.classList.remove('column-target'));
        });
        th.addEventListener('drop', e => {
          if (dragging === null) return;
          e.preventDefault();
          const next = order.filter(id => id !== dragging);
          next.splice(order.indexOf(index), 0, dragging);
          dragging = null;
          th.classList.remove('column-target');
          arrange(next);
          try { localStorage.setItem(orderKey, JSON.stringify(order)); } catch (_) {}
        });
        th.classList.add('table-resizable-heading');
        const handle = document.createElement('span');
        handle.className = 'table-resize-handle';
        handle.title = 'Перетащите для изменения ширины столбца';
        handle.setAttribute('aria-hidden', 'true');
        th.append(handle);
        handle.addEventListener('pointerdown', event => {
          if (event.button !== 0) return;
          event.preventDefault();
          event.stopPropagation();
          const startX = event.clientX;
          const startWidth = parseFloat(columns[index].style.width);
          handle.setPointerCapture(event.pointerId);
          document.body.classList.add('table-column-resizing');

          const move = e => {
            if (e.pointerId !== event.pointerId) return;
            const widths = Object.fromEntries([...group.children].map((col, i) => [
              'c' + col.dataset.column + '-n' + group.children.length, parseFloat(col.style.width)
            ]));
            widths['c' + index + '-n' + group.children.length] =
              clamp(startWidth + e.clientX - startX);
            apply(table, widths);
          };
          const finish = e => {
            if (e.pointerId !== event.pointerId) return;
            cleanup();
            persist(table, user, storageName);
          };
          const cancel = e => {
            if (e.pointerId !== event.pointerId) return;
            cleanup();
          };
          const cleanup = () => {
            handle.removeEventListener('pointermove', move);
            handle.removeEventListener('pointerup', finish);
            handle.removeEventListener('pointercancel', cancel);
            document.body.classList.remove('table-column-resizing');
          };
          handle.addEventListener('pointermove', move);
          handle.addEventListener('pointerup', finish);
          handle.addEventListener('pointercancel', cancel);
        });
        handle.addEventListener('click', event => {
          event.preventDefault();
          event.stopPropagation();
        });
      });
    });
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
})();
