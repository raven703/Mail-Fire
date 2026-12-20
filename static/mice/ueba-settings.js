(() => {
  function sync(row) {
    const mode = row.querySelector('[name$="_mode"]').value;
    for (const [suffix, inactive] of [['threshold', 'auto'], ['sensitivity', 'manual']]) {
      const field = row.querySelector(`[name$="_${suffix}"]:not([type=hidden])`);
      // Disabled controls are omitted from POST. Mirror only their retained values.
      field.parentElement.querySelector('[data-retained]')?.remove();
      field.disabled = mode === inactive && !field.parentElement.querySelector('.errorlist');
      if (field.disabled) {
        const hidden = document.createElement('input');
        hidden.type = 'hidden';
        hidden.dataset.retained = '';
        hidden.name = field.name;
        hidden.value = field.value;
        field.after(hidden);
      }
    }
  }
  function init() {
    document.querySelectorAll('#ueba-config [data-detector]').forEach(sync);
  }
  document.addEventListener('change', event => {
    if (event.target.matches('#ueba-config select[name$="_mode"]')) sync(event.target.closest('tr'));
  });
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
  window.addEventListener('pageshow', init);
})();

// Let HTMX manage one poll per fragment. A hidden tab never sends a poll.
document.addEventListener('htmx:beforeRequest', event => {
  if (event.detail.elt.id === 'ueba-progress' && document.hidden) event.preventDefault();
});
document.addEventListener('htmx:beforeSwap', event => {
  if (event.detail.target?.id !== 'ueba-progress') return;
  const table = event.detail.target.querySelector('.ui-table-scroll');
  if (table) event.detail.xhr.uebaScroll = [table.scrollLeft, table.scrollTop];
});
document.addEventListener('htmx:afterSwap', event => {
  const pos = event.detail.xhr?.uebaScroll;
  if (pos) document.querySelector('#ueba-progress .ui-table-scroll')?.scrollTo(...pos);
});
