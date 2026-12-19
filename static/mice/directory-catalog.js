/* Live search remains on the shared HTMX path. Only explicit Enter pins. */
(() => {
  function pin(form) {
    const field = form.elements.q;
    const value = field.value.trim().slice(0, 200);
    if (!value) return;
    const existing = [...form.querySelectorAll('input[name="filter"]')];
    if (existing.length >= 12 && !existing.some(input => input.value === value)) return;
    if (!existing.some(input => input.value === value)) {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = 'filter';
      input.value = value;
      form.append(input);
    }
    field.value = '';
    // Advance the shared filter revision so a previously dispatched live
    // request cannot overwrite the newly pinned query.
    field.dispatchEvent(new Event('input', {bubbles:true}));
    form.requestSubmit();
  }
  document.addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.isComposing || !event.target.matches('[data-catalog-filters] input[name="q"]')) return;
    event.preventDefault();
    pin(event.target.form);
  });
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-catalog-pin]');
    if (!button) return;
    event.preventDefault();
    pin(button.form);
  });
})();
