/* Progressive enhancement: native links/forms remain the no-JS fallback. */
(() => {
  htmx.config.historyCacheSize = 0;
  htmx.config.refreshOnHistoryMiss = true;
  htmx.config.allowEval = false;
  htmx.config.allowScriptTags = false;
  // The workspace starts below a sticky toolbar. Scrolling the swap target
  // itself to the viewport top hides its heading/period behind that toolbar.
  htmx.config.scrollIntoViewOnBoost = false;

  // Opt-in read-only filters; retain native submit as a no-JS fallback.
  const filterSelector = 'form[data-live-filter]';
  const timers = new WeakMap();
  let filterRevision = 0;
  function scheduleFilter(event, delay) {
    const field = event.target;
    const form = field.closest(filterSelector);
    if (!form || !field.name || field.type === 'hidden' || event.isComposing) return;
    filterRevision++;
    clearTimeout(timers.get(form));
    timers.set(form, setTimeout(() => {
      if (form.isConnected && form.checkValidity()) form.requestSubmit();
    }, delay));
  }
  document.addEventListener('input', event => {
    if (event.target.matches('input:not([type]), input[type=text], input[type=search]')) scheduleFilter(event, 350);
  });
  document.addEventListener('compositionend', event => scheduleFilter(event, 350));
  document.addEventListener('change', event => {
    if (event.target.matches('select, input[type=checkbox], input[type=radio], input[type=date], input[type=datetime-local]')) scheduleFilter(event, 0);
  });
  document.addEventListener('submit', event => {
    if (event.target.matches(filterSelector)) {
      clearTimeout(timers.get(event.target));
      event.target.querySelectorAll('[name="page"]').forEach(field => field.remove());
    }
  }, true);
  function updateCategoryClear(field) {
    const button = field.closest('.category-search-field')?.querySelector('[data-clear-category-search]');
    if (button) button.disabled = !field.value;
  }
  document.addEventListener('input', event => {
    if (event.target.matches('.category-search-field input')) updateCategoryClear(event.target);
  });
  function clearCategorySearch(field) {
    field.value = '';
    field.focus({preventScroll: true});
    updateCategoryClear(field);
    scheduleFilter({target: field}, 0);
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-clear-category-search]');
    if (!button) return;
    clearCategorySearch(button.closest('.category-search-field').querySelector('input'));
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.isComposing ||
        !event.target.matches('form[data-live-filter="categories"] .category-search-field input')) return;
    event.preventDefault();
    event.stopPropagation();
    clearCategorySearch(event.target);
  });
  function prepareFilters(root) {
    root.querySelectorAll('.category-search-field input').forEach(updateCategoryClear);
    root.querySelectorAll(filterSelector).forEach(form => {
      form.setAttribute('hx-sync', '#mice-content:replace');
      form.querySelectorAll('input:not([type=hidden]), select').forEach((field, i) => {
        if (!field.id) field.id = 'live-' + form.dataset.liveFilter + '-' + i;
      });
      form.querySelectorAll('[data-live-submit]').forEach(button => button.hidden = true);
      htmx.process(form);
    });
  }
  document.addEventListener('htmx:beforeRequest', event => {
    if (event.detail.elt.matches(filterSelector)) event.detail.xhr.miceFilterRevision = filterRevision;
    if (event.detail.elt.closest('[data-date-sort]')) {
      const advanced = document.querySelector('#mice-content .ui-filter-advanced');
      if (advanced) event.detail.xhr.miceAdvancedOpen = advanced.open;
    }
  });
  document.addEventListener('htmx:beforeSwap', event => {
    // Only opt in to swapping our rendered validation responses, not generic
    // 400 pages (CSRF/upload limits/proxy errors must remain request failures).
    if (event.detail.xhr.status === 400 && event.detail.xhr.getResponseHeader('X-MICE-Form-Errors') === 'true') {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
    const revision = event.detail.xhr.miceFilterRevision;
    if (revision !== undefined && (revision !== filterRevision || event.detail.xhr.miceGeneration !== generation)) {
      event.detail.shouldSwap = false;
      event.preventDefault();
      return;
    }
    const active = document.activeElement;
    if (revision !== undefined && active && active.closest(filterSelector)) {
      event.detail.xhr.miceFilterFocus = {
        id: active.id, start: active.selectionStart, end: active.selectionEnd,
        direction: active.selectionDirection,
      };
    }
  });
  document.addEventListener('htmx:afterSwap', event => {
    if (event.detail.xhr && event.detail.xhr.miceAdvancedOpen !== undefined) {
      const advanced = document.querySelector('#mice-content .ui-filter-advanced');
      if (advanced) advanced.open = event.detail.xhr.miceAdvancedOpen;
    }
    const saved = event.detail.xhr && event.detail.xhr.miceFilterFocus;
    if (!saved) return;
    prepareFilters(document);
    const field = document.getElementById(saved.id);
    if (!field) return;
    field.focus({preventScroll: true});
    if (saved.start !== null && typeof field.setSelectionRange === 'function') {
      field.setSelectionRange(saved.start, saved.end, saved.direction);
    }
  });

  function initialize(root = document) {
    prepareFilters(root);
    const globalPeriod = document.querySelector('[data-global-period]');
    if (globalPeriod) {
      const dates = new URLSearchParams();
      ['range', 'start', 'end', 'start_offset', 'end_offset'].forEach(key => {
        const input = globalPeriod.elements[key];
        const value = input && (input.dataset.dateValue || input.value);
        if (input && !input.disabled && value && (globalPeriod.elements.range.value === 'custom' || key === 'range')) dates.set(key, value);
      });
      root.querySelectorAll('a[href]').forEach(link => {
        const url = new URL(link.href, location.href);
        if (!['/overview/', '/incidents/', '/messages/', '/analytics/'].includes(url.pathname)) return;
        const listNav = link.closest('.mice-navigation') && ['/messages/', '/incidents/'].includes(url.pathname);
        if (listNav) {
          if (url.search && !link.dataset.periodHref && !link.dataset.restoredHref) return;
          url.search = '';
        }
        if (link.closest('.mice-navigation') || (!url.searchParams.has('range') && !url.searchParams.has('start'))) {
          if (link.closest('.mice-navigation')) ['range', 'start', 'end', 'start_offset', 'end_offset'].forEach(key => url.searchParams.delete(key));
          dates.forEach((value, key) => url.searchParams.set(key, value));
          link.href = url.pathname + url.search;
          if (listNav) link.dataset.periodHref = link.href;
        }
      });
      document.querySelectorAll('#mice-content form[method="get"]:not([data-global-period])').forEach(form => {
        dates.forEach((value, key) => {
          if (form.elements[key]) return;
          const input = document.createElement('input');
          input.type = 'hidden'; input.name = key; input.value = value; form.append(input);
        });
      });
    }
    root.querySelectorAll('form[enctype="multipart/form-data"]').forEach(form => {
      form.setAttribute('hx-encoding', 'multipart/form-data');
      htmx.process(form);
    });
    root.querySelectorAll('a[href]').forEach(link => {
      const url = new URL(link.href, location.href);
      if (/\/(original|download)\/$/.test(url.pathname) || url.searchParams.has('export')) {
        link.setAttribute('hx-boost', 'false');
        htmx.process(link);
      }
      if (link.closest('.mice-navigation')) {
        const path = location.pathname;
        const section = /^\/(datasets|models)\//.test(path) ? '/models/' :
          /^\/(settings|retention|llm)\//.test(path) ? '/settings/' : path;
        if (section === url.pathname || section.startsWith(url.pathname)) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      }
    });
    const title = document.querySelector('[data-workspace-title]');
    const heading = document.querySelector('.mice-navigation a[aria-current="page"] .nav-label, #mice-content h1');
    if (title && heading) title.textContent = heading.textContent.trim();
  }
  document.addEventListener('DOMContentLoaded', () => initialize());
  // Stage period/sort swaps only replace the monitor, not the workspace.
  // Keep the viewport at the position immediately before that swap.
  document.addEventListener('htmx:beforeSwap', event => {
    if (event.detail.target?.id === 'monitor-live' &&
        event.detail.requestConfig?.elt?.hasAttribute('data-stage-filter')) {
      event.detail.xhr.miceStageScroll = {left: scrollX, top: scrollY};
    }
  });
  document.addEventListener('htmx:afterSettle', event => {
    if (event.detail.target && event.detail.target.id === 'my-work-count') return;
    initialize();
    if (event.detail.target?.id === 'monitor-live' && event.detail.xhr?.miceStageScroll) {
      window.scrollTo({...event.detail.xhr.miceStageScroll, behavior: 'instant'});
    }
    if (event.detail.target && event.detail.target.id === 'mice-content') {
      document.body.dispatchEvent(new Event('mice-work-changed', {bubbles: true}));
    }
    if (event.detail.target && event.detail.target.id === 'mice-content' && (!event.detail.xhr || event.detail.xhr.miceFilterRevision === undefined)) window.scrollTo(0, 0);
  });
  document.addEventListener('htmx:configRequest', event => {
    if (event.detail.elt.id === 'overview-live') event.detail.headers['X-MICE-Period-Poll'] = 'true';
    const token = document.querySelector('[name=csrfmiddlewaretoken]');
    if (token) event.detail.headers['X-CSRFToken'] = token.value;
  });
  let generation = 0;
  document.addEventListener('htmx:beforeRequest', event => {
    if (!['overview-live', 'my-work-count'].includes(event.detail.elt.id)) generation++;
    event.detail.xhr.miceGeneration = generation;
  });
  document.addEventListener('htmx:beforeSwap', event => {
    if (event.detail.xhr.getResponseHeader('X-MICE-Period-Poll') === 'true' && event.detail.xhr.miceGeneration !== generation) {
      event.detail.shouldSwap = false;
      return;
    }
    if ([400, 409, 422].includes(event.detail.xhr.status) &&
        (event.detail.xhr.miceFilterRevision === undefined ||
         (event.detail.xhr.miceFilterRevision === filterRevision && event.detail.xhr.miceGeneration === generation)) &&
        (event.detail.xhr.getResponseHeader('Content-Type') || '').includes('text/html')) {
      event.detail.shouldSwap = true;
      event.detail.isError = false;
    }
  });
  function requestStatus(event, message) {
    const status = document.getElementById('workspace-status');
    if (status && event.detail.target?.id !== "record-results" && !['monitor-live', 'overview-live', 'my-work-count', 'analytics-result'].includes(event.detail.elt.id)) status.textContent = message;
  }
  document.addEventListener('htmx:beforeRequest', event => requestStatus(event, 'Загрузка…'));
  document.addEventListener('htmx:afterRequest', event => {
    requestStatus(event, event.detail.successful ? '' : 'Не удалось выполнить запрос. Повторите действие.');
    const dialog = event.detail.elt.closest('dialog[data-editor]');
    if (dialog && !event.detail.successful) {
      dialog.dataset.busy = 'false';
      const saveStatus = dialog.querySelector('[data-category-save-status]');
      if (saveStatus) saveStatus.textContent = 'Не удалось сохранить. Повторите действие.';
      dialog.querySelectorAll('[data-dialog-close]').forEach(button => button.disabled = false);
    }
  });
  document.addEventListener('htmx:beforeCleanupElement', event => {
    if (event.detail.elt.querySelector && event.detail.elt.querySelector('dialog[open]')) document.body.style.overflow = '';
  });
})();