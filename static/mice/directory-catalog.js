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
  function initializeEmployees() {
    document.querySelectorAll('select[data-employee-select]').forEach(select => {
      if (select.dataset.initialized) return;
      select.dataset.initialized = '1';
      const input = document.createElement('input');
      input.type = 'search';
      input.placeholder = 'Найти сотрудника по имени или адресу';
      input.setAttribute('aria-label', 'Поиск сотрудника');
      select.before(input);
      let timer, controller;
      input.addEventListener('input', () => {
        clearTimeout(timer);
        if (controller) controller.abort();
        timer = setTimeout(async () => {
          controller = new AbortController();
          try {
            const response = await fetch(select.dataset.employeeSelect + '?q=' + encodeURIComponent(input.value), {signal: controller.signal});
            if (!response.ok) return;
            const data = await response.json();
            const chosen = select.selectedOptions[0]?.cloneNode(true);
            select.replaceChildren(new Option('---------', ''));
            if (chosen?.value) select.append(chosen);
            for (const row of data.results) {
              if (row.id !== chosen?.value) select.append(new Option(row.label, row.id));
            }
          } catch (error) {
            if (error.name !== 'AbortError') input.setAttribute('title', 'Поиск недоступен. Повторите запрос.');
          }
        }, 250);
      });
    });
  }
  document.addEventListener('DOMContentLoaded', initializeEmployees);
  document.addEventListener('htmx:load', initializeEmployees);
  initializeEmployees();
  document.addEventListener('change', event => {
    const field = event.target;
    if (field.matches('[data-directory-mappings]')) {
      const mapping = JSON.parse(field.dataset.directoryMappings)[field.value];
      for (const [key, value] of Object.entries(mapping)) {
        const input = field.form.elements['attribute_' + key];
        if (input) input.value = value;
      }
    }
    if (field.matches('[data-directory-protocol]')) {
      const port = field.form.elements.port;
      if (port && ['389', '636', ''].includes(port.value)) port.value = field.value === 'ldaps' ? '636' : '389';
    }
  });
})();
