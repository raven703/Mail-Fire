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
