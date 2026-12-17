/* Accessible progressive tabs: every section remains visible without JavaScript. */
(() => {
  let recordHeaderObserver;
  function initializeRecordHeaders() {
    recordHeaderObserver?.disconnect();
    const header = document.querySelector('.record-sticky-header');
    if (!header) return;
    const detail = header.closest('.detail') || header.closest('section');
    if (!detail) return;
    const topbar = document.querySelector('.native-topbar');
    const update = () => {
      const topbarPosition = topbar && getComputedStyle(topbar).position;
      const offset = topbar && ['sticky', 'fixed'].includes(topbarPosition) ? topbar.getBoundingClientRect().height : 0;
      const height = header.getBoundingClientRect().height;
      header.classList.toggle('record-header-static', height > (window.innerHeight - offset) / 2);
      detail.style.setProperty('--record-top-offset', `${offset + 6}px`);
      const pinned = getComputedStyle(header).position === 'sticky';
      detail.style.setProperty('--record-scroll-offset', `${offset + (pinned ? height + 6 : 0) + 12}px`);
    };
    update();
    if (typeof ResizeObserver !== 'undefined') {
      recordHeaderObserver = new ResizeObserver(update);
      recordHeaderObserver.observe(header);
      if (topbar) recordHeaderObserver.observe(topbar);
    }
  }
  window.addEventListener('resize', initializeRecordHeaders);
  function initialize() {
    initializeRecordHeaders();
    document.querySelectorAll('#trainer-import form').forEach(form => {
      const all = form.querySelector('[data-import-select-all]');
      if (!all || all.dataset.ready) return;
      all.dataset.ready = 'true';
      const boxes = Array.from(form.querySelectorAll('input[type="checkbox"][name="models"]'));
      const update = () => {
        const count = boxes.filter(box => box.checked).length;
        all.checked = count === boxes.length;
        all.indeterminate = count > 0 && count < boxes.length;
        form.querySelector('[data-import-selection-count]').textContent = `Выбрано: ${count} / ${boxes.length}`;
        form.querySelector('[data-import-confirm]').disabled = count === 0;
      };
      all.addEventListener('change', () => { boxes.forEach(box => { box.checked = all.checked; }); update(); });
      boxes.forEach(box => box.addEventListener('change', update));
      form.addEventListener('submit', event => { if (!boxes.some(box => box.checked)) event.preventDefault(); });
      update();
    });
    document.querySelectorAll('[data-document-viewer]').forEach(form => {
      if (form.dataset.ready) return;
      form.dataset.ready = 'true';
      const image = form.querySelector('[data-viewer-image]');
      const status = form.querySelector('[data-viewer-status]');
      const previous = form.querySelector('[data-viewer-prev]');
      const next = form.querySelector('[data-viewer-next]');
      const page = form.elements.page;
      const panel = form.closest('[role="tabpanel"]');
      let pages = Number(page.max), controller, objectUrl;
      const cancel = () => {
        if (controller) controller.abort();
        controller = null;
      };
      const dispose = () => {
        cancel();
        if (objectUrl) URL.revokeObjectURL(objectUrl);
      };
      const load = async () => {
        if (panel.hidden || !form.reportValidity()) return;
        cancel();
        const request = new AbortController();
        controller = request;
        previous.disabled = next.disabled = true;
        image.hidden = true;
        status.textContent = 'Подготовка страницы…';
        try {
          const url = form.dataset.pageUrl + '?' + new URLSearchParams(new FormData(form));
          const response = await fetch(url, {signal: request.signal, cache: 'no-store'});
          if (!response.ok || response.headers.get('Content-Type') !== 'image/png') {
            throw new Error('Безопасный просмотр недоступен. Откройте распознанный текст.');
          }
          const blob = await response.blob();
          if (request.signal.aborted || !form.isConnected) return;
          if (objectUrl) URL.revokeObjectURL(objectUrl);
          objectUrl = URL.createObjectURL(blob);
          image.src = objectUrl;
          image.hidden = false;
          pages = Number(response.headers.get('X-Document-Pages')) || 1;
          page.max = Math.min(1000, pages);
          form.querySelector('[data-viewer-pages]').textContent = '/ ' + pages;
          status.textContent = '';
        } catch (error) {
          if (!request.signal.aborted && form.isConnected) status.textContent = error.message;
        } finally {
          if (controller === request) {
            previous.disabled = Number(page.value) <= 1;
            next.disabled = Number(page.value) >= Number(page.max) || image.hidden;
          }
        }
      };
      form.addEventListener('submit', event => { event.preventDefault(); load(); });
      previous.addEventListener('click', () => { page.stepDown(); load(); });
      next.addEventListener('click', () => { page.stepUp(); load(); });
      form.elements.scale.addEventListener('change', load);
      form.elements.highlight.addEventListener('change', load);
      panel.addEventListener('mice:tab', () => panel.hidden ? cancel() : load());
      form.addEventListener('mice:dispose', dispose);
    });
    document.querySelectorAll('[data-date-range]').forEach(group => {
      if (group.dataset.ready) return;
      group.dataset.ready = 'true';
      const start = group.querySelector('[name="start"]');
      const end = group.querySelector('[name="end"]');
      const period = group.querySelector('[data-period]');
      const form = period.form;
      [start, end].forEach(input => {
        const saved = input.dataset.dateValue;
        if (!saved) return;
        if (/[zZ]|[+-]\d\d:\d\d$/.test(saved)) {
          const date = new Date(saved);
          input.value = new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
        } else input.value = saved;
      });
      group.querySelector('[data-timezone]').textContent = 'Часовой пояс: ' + Intl.DateTimeFormat().resolvedOptions().timeZone;
      const update = () => {
        const custom = period.value === 'custom';
        group.querySelectorAll('[data-custom-date]').forEach(label => label.hidden = !custom);
        start.disabled = end.disabled = !custom;
        form.elements.start_offset.disabled = form.elements.end_offset.disabled = !custom;
        form.elements.start_offset.value = start.value ? -new Date(start.value).getTimezoneOffset() : '';
        form.elements.end_offset.value = end.value ? -new Date(end.value).getTimezoneOffset() : '';
        end.setCustomValidity(start.value && end.value && start.value >= end.value ? 'Начало должно предшествовать окончанию' : '');
      };
      period.addEventListener('change', () => {
        update();
        if (period.value !== 'custom' && group.dataset.autoPeriod === 'true') form.requestSubmit();
      });
      start.addEventListener('input', update);
      end.addEventListener('input', update);
      const submitCustom = () => {
        update();
        if (group.dataset.autoPeriod === 'true' && period.value === 'custom' && start.value && end.value && form.checkValidity()) form.requestSubmit();
      };
      start.addEventListener('change', submitCustom);
      end.addEventListener('change', submitCustom);
      update();
    });
    document.querySelectorAll('[data-structured-rule]').forEach(editor => {
      if (editor.dataset.ready) return;
      editor.dataset.ready = 'true';
      const kind = editor.querySelector('[name$="kind"]');
      const mode = editor.querySelector('[name$="match_type"]');
      const rows = [...editor.querySelectorAll('[data-term-row]')];
      const textInput = row => row.querySelector('input[name$="_text"]');
      const weightInput = row => row.querySelector('input[name$="_weight"]');
      const requiredInput = row => row.querySelector('input[type="checkbox"]');
      const addButton = editor.querySelector('[data-add-term]');
      const summary = () => {
        const active = rows.filter(row => textInput(row).value.trim());
        const weight = active.reduce((sum, row) => sum + (Number(weightInput(row).value) || 0), 0);
        const required = active.filter(row => requiredInput(row).checked).length;
        editor.querySelector('[data-term-count]').textContent = active.length + ' из ' + rows.length;
        editor.querySelector('[data-term-summary]').textContent = 'Суммарный вес: ' + weight + ' · Обязательных: ' + required;
        editor.querySelector('[data-terms-empty]').hidden = rows.some(row => !row.hidden);
        addButton.disabled = rows.every(row => !row.hidden);
      };
      rows.forEach(row => {
        row.hidden = !textInput(row).value && !row.querySelector('.errorlist');
        row.querySelector('[data-remove-term]').addEventListener('click', () => {
          // Move the cleared slot to the end: a subsequently added term must
          // append, not silently precede existing terms in ordered rules.
          textInput(row).value = '';
          weightInput(row).value = 1;
          requiredInput(row).checked = false;
          row.hidden = true;
          const index = rows.indexOf(row);
          rows.splice(index, 1);
          rows.push(row);
          row.parentElement.append(row);
          // Keep the server's fixed field indices in visual order on submit.
          rows.forEach((item, i) => item.querySelectorAll('input').forEach(input => {
            const oldId = input.id;
            input.name = input.name.replace(/term_\d+_/, 'term_' + i + '_');
            input.id = input.id.replace(/term_\d+_/, 'term_' + i + '_');
            const label = [...item.querySelectorAll('label')].find(label => label.htmlFor === oldId);
            if (label) label.htmlFor = input.id;
          }));
          summary();
          const next = rows.slice(index).find(item => !item.hidden) || [...rows].reverse().find(item => !item.hidden);
          (next ? textInput(next) : addButton).focus();
        });
      });
      addButton.addEventListener('click', () => {
        const row = rows.find(item => item.hidden);
        if (row) { row.hidden = false; textInput(row).focus(); summary(); }
      });
      editor.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.isComposing ||
            !event.target.matches('[data-term-row] input:not([type="checkbox"])')) return;
        event.preventDefault();
        if (event.repeat) return;
        const row = event.target.closest('[data-term-row]');
        if (!textInput(row).value.trim()) { textInput(row).focus(); return; }
        if (!textInput(row).reportValidity() || !weightInput(row).reportValidity()) return;
        const next = rows.slice(rows.indexOf(row) + 1).find(item => !item.hidden);
        if (next) textInput(next).focus();
        else if (!addButton.disabled) addButton.click();
      });
      editor.addEventListener('input', summary);
      editor.addEventListener('change', summary);
      summary();
      const mlModel = editor.querySelector('[name$="model_sha256"]');
      const mlThreshold = editor.querySelector('[name$="min_confidence"]');
      const modelThresholds = editor.querySelector('[name$="model_thresholds"]');
      const splitting = editor.querySelector('[name$="configure_context"]');
      const dual = editor.querySelector('[name$="dual_threshold"]');
      const updateML = () => {
        if (!mlModel) return;
        const explicit = Boolean(mlModel.value);
        const multitask = JSON.parse(mlModel.dataset.modelEngines || '{}')[mlModel.value] === 'rubert-multitask';
        if (dual) {
          editor.querySelector('[data-ml-dual]').hidden = !multitask;
          dual.disabled = kind.value !== 'ml' || !multitask;
          if (!multitask) dual.checked = false;
          if (dual.checked) { modelThresholds.checked = false; splitting.checked = false; }
          modelThresholds.disabled = kind.value !== 'ml' || dual.checked;
        }
        editor.querySelector('[data-ml-threshold]').hidden = modelThresholds.checked;
        mlThreshold.disabled = kind.value !== 'ml' || modelThresholds.checked;
        const effective = editor.querySelector('[data-ml-effective-threshold]');
        if (effective && explicit) {
          const value = modelThresholds.checked ? JSON.parse(mlModel.dataset.modelThresholds || '{}')[mlModel.value] : mlThreshold.value;
          effective.textContent = dual?.checked
            ? 'Нижний порог: ' + (JSON.parse(mlModel.dataset.modelThresholds || '{}')[mlModel.value] ?? 'неизвестен') + ' · Верхний порог: ' + mlThreshold.value
            : 'Фактический порог: ' + (value ?? 'неизвестен') + ' · Источник: ' + (modelThresholds.checked ? 'Модель' : 'Индивидуальное правило');
        } else if (effective && !modelThresholds.checked) {
          effective.textContent = 'Фактический порог: ' + mlThreshold.value + ' · Источник: Индивидуальное правило';
        } else if (effective) {
          effective.textContent = 'Источник: Модель · Пороги активных моделей: ' + (mlModel.dataset.activeThresholds || 'нет доступных моделей');
        }
        editor.querySelector('[data-ml-context]').hidden = !explicit || multitask;
        if (multitask) splitting.checked = false;
        editor.querySelector('[data-ml-context-options]').hidden = !splitting.checked;
      };
      if (mlModel) {
        mlModel.addEventListener('change', () => {
          const threshold = JSON.parse(mlModel.dataset.modelThresholds || '{}')[mlModel.value];
          if (!mlThreshold.value) mlThreshold.value = threshold ?? '';
          if (!mlModel.value) splitting.checked = false;
          updateML();
        });
        dual?.addEventListener('change', updateML);
        modelThresholds.addEventListener('change', updateML);
        mlThreshold.addEventListener('input', updateML);
        splitting.addEventListener('change', updateML);
        updateML();
      }
      const update = () => {
        const independent = editor.querySelector('[data-independent-detection]');
        if (independent) {
          independent.hidden = !['keywords', 'regex', 'reference', 'native', 'semantic'].includes(kind.value);
          independent.querySelector('input').disabled = independent.hidden;
        }
        editor.querySelectorAll('[data-rule-kind]').forEach(panel => {
          panel.hidden = !panel.dataset.ruleKind.split(' ').includes(kind.value);
          // Hidden controls still participate in native constraint validation.
          // Only the selected detector's settings belong in the submitted form.
          panel.querySelectorAll('input, select, textarea').forEach(field => field.disabled = panel.hidden);
        });
        const visualMethod = editor.querySelector('[name$="-method"], [name="method"]');
        editor.querySelectorAll('[data-visual-method]').forEach(panel => {
          panel.hidden = kind.value !== 'visual' || !panel.dataset.visualMethod.split(' ').includes(visualMethod?.value);
          panel.querySelectorAll('input, select, textarea').forEach(field => field.disabled = panel.hidden);
        });
        const detector = editor.querySelector('[name$="detector"]');
        editor.querySelectorAll('[data-native-code]').forEach(panel => {
          panel.hidden = kind.value !== 'native' || panel.dataset.nativeCode !== detector?.value;
          panel.querySelectorAll('input, select, textarea').forEach(field => field.disabled = panel.hidden);
        });
        const formats = editor.querySelector('[data-native-formats]');
        if (formats) {
          formats.hidden = !['INN', 'PHONE', 'RU_SNILS', 'RU_PASSPORT'].includes(detector?.value);
          formats.querySelectorAll('select').forEach(field => field.disabled = kind.value !== 'native' || formats.hidden);
        }
        updateML();
        editor.querySelector('[data-flexible-terms]').hidden = mode.value !== 'flexible';
        const phrases = editor.querySelector('[data-rule-phrases]');
        phrases.hidden = mode.value === 'flexible' && !phrases.querySelector('textarea').value.trim() && !phrases.querySelector('.errorlist');
      };
      editor.querySelector('[name$="detector"]')?.addEventListener('change', update);
      editor.querySelector('[name$="-method"], [name="method"]')?.addEventListener('change', update);
      kind.addEventListener('change', update); mode.addEventListener('change', update); update();
    });
    document.querySelectorAll('[data-rule-formset]').forEach(group => {
      if (group.dataset.ready) return;
      group.dataset.ready = 'true';
      const total = group.querySelector('[name$="-TOTAL_FORMS"]');
      const button = group.querySelector('[data-add-rule]');
      const activeCount = group.querySelector('[data-active-rule-count]');
      const hideDeleted = details => {
        const checkbox = details.querySelector('[name$="-DELETE"]');
        if (!checkbox || !checkbox.checked) return;
        details.hidden = true;
        details.setAttribute('data-deleted', '');
        details.open = false;
        // Submit the deletion flag and the existing row ID, but not invalid
        // controls in a deleted rule. Preserve formset indices and TOTAL_FORMS.
        details.querySelectorAll('[data-structured-rule] input, [data-structured-rule] select, [data-structured-rule] textarea').forEach(input => {
          if (input === checkbox || input.type === 'hidden') return;
          input.disabled = true;
        });
      };
      group.querySelectorAll('.category-rule-form').forEach(hideDeleted);
      group.addEventListener('click', event => {
        const action = event.target.closest('[data-delete-rule], [data-edit-rule], [data-toggle-rule]');
        if (!action) return;
        event.preventDefault(); event.stopPropagation();
        const details = action.closest('.category-rule-form');
        const panel = details.closest('[role="tabpanel"]');
        const top = panel ? panel.scrollTop : 0;
        if (action.hasAttribute('data-toggle-rule')) {
          const enabled = details.querySelector('[name$="-enabled"]');
          if (enabled && !enabled.disabled) {
            enabled.checked = !enabled.checked;
            enabled.dispatchEvent(new Event('change', {bubbles: true}));
          }
        } else if (action.hasAttribute('data-edit-rule')) {
          details.open = !details.open;
        } else {
          const checkbox = details.querySelector('[name$="-DELETE"]');
          const title = details.querySelector('[data-rule-title]').textContent;
          if (!window.confirm('Удалить правило «' + title + '»? Изменение применяется при сохранении категории.')) return;
          checkbox.checked = true;
          hideDeleted(details);
          checkbox.dispatchEvent(new Event('change', {bubbles: true}));
        }
        if (panel) panel.scrollTop = top;
      });
      const refresh = () => {
        const forms = [...group.querySelectorAll('.category-rule-form')];
        let count = 0, active = 0;
        forms.forEach(details => {
          const editor = details.querySelector('[data-structured-rule]');
          const value = suffix => editor.querySelector('[name$="-' + suffix + '"]')?.value ?? '';
          const title = value('title');
          const deleted = editor.querySelector('[name$="-DELETE"]');
          const enabled = editor.querySelector('[name$="-enabled"]');
          const live = !(deleted && deleted.checked);
          if (!live) { hideDeleted(details); return; }
          const isActive = Boolean(enabled && enabled.checked);
          const toggle = details.querySelector('[data-toggle-rule]');
          if (toggle) {
            toggle.hidden = !live;
            toggle.setAttribute('aria-checked', String(isActive));
            toggle.setAttribute('aria-label', (isActive ? 'Выключить ' : 'Включить ') + (title || 'правило'));
            toggle.title = isActive ? 'Правило включено' : 'Правило выключено';
          }
          details.toggleAttribute('data-inactive-rule', live && !isActive);
          const status = details.querySelector('[data-rule-status]');
          if (status) status.textContent = !live ? 'Удалено' : isActive ? 'Включено' : 'Выключено';
          if (title.trim() && live) {
            count++;
            if (isActive) active++;
          }
          details.querySelector('[data-rule-title]').textContent = title || 'Новое правило';
          const kinds = {keywords: 'Ключевые слова', regex: 'Регулярное выражение', reference: 'Эталонные документы', ml: 'Модель машинного обучения', horizon: 'Horizon Zero-shot', llm: 'Внешняя LLM', native: 'Встроенный детектор', visual: 'Визуальный детектор', semantic: 'Семантический поиск'};
          const kind = value('kind');
          const summary = [kinds[kind] || 'Тип не выбран'];
          if (kind === 'keywords' && value('match_type') === 'flexible') {
            const terms = [...editor.querySelectorAll('[data-term-row] input[name$="_text"]')].filter(input => input.value.trim()).length;
            summary.push('Терминов: ' + terms, 'Порог: ' + value('min_score'), 'Окно: ' + value('window'));
          }
          if (kind === 'visual') {
            const method = value('method') || 'combined';
            summary.push(({russian_docs: 'RussianDocsOCR', vector: 'DINOv2', combined: 'DINOv2 + OpenCV'})[method] || method,
              'Порог: ' + (value(method === 'russian_docs' ? 'russian_docs_threshold' : 'visual_similarity') || '—'));
          }
          const inherited = editor.querySelector('[data-inherit-risk]')?.checked;
          const base = editor.closest('form')?.querySelector('[data-category-risk] [data-risk-range]')?.value ?? editor.dataset.baseRisk;
          const risk = inherited ? base : value('risk');
          summary.push('Риск ' + (risk !== '' && Number.isFinite(Number(risk)) ? risk : '—'), inherited ? 'Категория' : 'Индивидуальный');
          details.querySelector('[data-rule-meta]').textContent = summary.join(' · ');
        });
        const tabs = group.closest('[data-category-tabs]');
        const badge = tabs && tabs.querySelector('[data-rule-count]');
        if (badge) badge.textContent = '(' + count + ')';
        if (activeCount) activeCount.textContent = 'Активных: ' + active + ' из ' + count;
        const liveCount = forms.filter(details => !details.hasAttribute('data-deleted')).length;
        button.disabled = Number(total.value) >= Number(group.dataset.ruleLimit || 105) || liveCount >= Number(group.dataset.liveRuleLimit || 100);
      };
      group.addEventListener('input', refresh);
      group.addEventListener('change', refresh);
      group.addEventListener('toggle', event => {
        if (!event.target.matches('.category-rule-form') || !event.target.open) return;
        if (event.target.hasAttribute('data-deleted')) event.target.open = false;
      }, true);
      button.addEventListener('click', () => {
        const index = Number(total.value);
        if (button.disabled || index >= Number(group.dataset.ruleLimit || 105)) return;
        const template = group.querySelector('[data-empty-rule]');
        const fragment = template.content.cloneNode(true);
        fragment.querySelectorAll('*').forEach(element => {
          [...element.attributes].forEach(attribute => {
            if (attribute.value.includes('__prefix__')) element.setAttribute(attribute.name, attribute.value.replaceAll('__prefix__', index));
          });
        });
        const added = fragment.querySelector('.category-rule-form');
        group.insertBefore(fragment, template);
        added.dataset.newRule = 'true';
        total.value = index + 1;
        initialize();
        refresh();
      });
      refresh();
    });
    document.querySelectorAll('[data-navigation-toggle]').forEach(button => {
      if (button.dataset.ready) return;
      button.dataset.ready = 'true';
      button.addEventListener('click', () => {
        const collapsed = document.body.classList.toggle('navigation-collapsed');
        button.setAttribute('aria-expanded', String(!collapsed));
        button.setAttribute('aria-label', collapsed ? 'Развернуть меню' : 'Свернуть меню');
      });
    });
    document.querySelectorAll('[data-select-page]').forEach(toggle => {
      if (toggle.dataset.ready) return;
      toggle.dataset.ready = 'true';
      const form = toggle.form;
      const boxes = () => [...document.querySelectorAll('input[type="checkbox"]')].filter(box => box.form === form && box.name === toggle.dataset.selectPage && !box.disabled);
      const update = () => {
        const items = boxes(), count = items.filter(box => box.checked).length;
        toggle.checked = items.length > 0 && count === items.length;
        toggle.indeterminate = count > 0 && count < items.length;
        form.querySelector('[data-selection-count]').textContent = 'Выбрано: ' + count;
        const claim = form.querySelector('[data-bulk-claim]');
        if (claim) {
          claim.disabled = count === 0;
          toggle.disabled = items.length === 0;
        }
        form.querySelectorAll('[data-bulk-training-selected]').forEach(button => button.disabled = count === 0);
        const reanalysis = form.querySelector('[data-reanalysis-selected]');
        if (reanalysis) {
          reanalysis.disabled = count === 0 || count > 50;
          reanalysis.title = count > 50 ? 'Для переанализа выберите не более 50 писем; массовая разметка доступна.' : '';
        }
        const approvalActions = form.querySelectorAll('[data-example-approval]');
        if (approvalActions.length) {
          toggle.disabled = items.length === 0;
          approvalActions.forEach(button => {
            button.disabled = items.some(box => box.checked && box.hasAttribute('data-example-in-dataset')) ||
              !items.some(box => box.checked && box.dataset.exampleState === button.dataset.exampleApproval);
          });
        }
      };
      if (form.id === 'approve-examples') {
        form.addEventListener('submit', event => {
          if (event.submitter?.name === 'scope') return;
          const message = event.submitter?.dataset.confirm;
          if (!message || !window.confirm(message)) event.preventDefault();
        });
      }
      toggle.addEventListener('change', () => { boxes().forEach(box => box.checked = toggle.checked); update(); });
      boxes().forEach(box => box.addEventListener('change', update));
      form.addEventListener('reset', () => setTimeout(() => { boxes().forEach(box => box.checked = false); update(); }, 0));
      update();
    });
    document.querySelectorAll('[data-bulk-training-form]').forEach(form => {
      if (form.dataset.ready) return;
      form.dataset.ready = 'true';
      const panel = (selector, visible) => {
        const node = form.querySelector(selector);
        if (!node) return;
        node.hidden = !visible;
        node.querySelectorAll('input, select, textarea, button').forEach(field => field.disabled = !visible);
      };
      const update = () => {
        const destination = form.elements.namedItem('destination').value;
        const replace = form.elements.namedItem('label_mode').value === 'replace';
        panel('[data-bulk-labels]', replace);
        panel('[data-bulk-new]', destination === 'new');
        panel('[data-bulk-existing]', destination === 'existing');
        form.querySelectorAll('[data-bulk-go-training]').forEach(button => button.disabled =
          destination === 'keep' || (destination === 'new' && form.elements.namedItem('purpose').value !== 'training'));
      };
      form.addEventListener('change', update);
      update();
    });
    document.querySelectorAll('[data-training-options]').forEach(form => {
      if (form.dataset.ready) return;
      form.dataset.ready = 'true';
      const category = form.elements.category;
      const panel = form.querySelector('[data-training-category]');
      const hint = form.querySelector('[data-training-hint]');
      if (!panel || !category || !form.elements.engine) return;
      const update = () => {
        const neural = form.elements.engine.value !== 'tfidf';
        panel.hidden = category.disabled = !neural;
        category.required = neural;
        hint.textContent = neural ? 'Обучение одной категории на положительных и отрицательных примерах. Базовая модель хранится локально.' : 'Общая многометочная модель.';
      };
      form.elements.engine.addEventListener('change', update);
      update();
    });
    document.querySelectorAll('[data-category-picker]').forEach(picker => {
      if (picker.dataset.ready) return;
      picker.dataset.ready = 'true';
      const groups = [...picker.querySelectorAll('[data-picker-group]')];
      const options = [...picker.querySelectorAll('[data-picker-option]')].map(option => ({
        node: option, box: option.querySelector('input[type="checkbox"]'), name: option.querySelector('[data-picker-name]').textContent.trim(),
      }));
      const search = picker.querySelector('[data-picker-search]');
      const input = search.querySelector('input');
      const selection = picker.querySelector('[data-picker-selection]');
      const chips = picker.querySelector('[data-picker-chips]');
      const reset = picker.querySelector('[data-picker-reset]');
      const choose = (box, checked) => {
        box.checked = checked;
        box.dispatchEvent(new Event('change', {bubbles: true}));
      };
      const update = () => {
        const selected = options.filter(option => option.box.checked);
        picker.querySelector('[data-picker-count]').textContent = selected.length + ' выбрано';
        chips.replaceChildren();
        for (const option of selected) {
          const chip = document.createElement('span');
          chip.className = 'policy-category-chip';
          chip.textContent = option.name;
          const remove = document.createElement('button');
          remove.type = 'button';
          remove.className = 'policy-category-chip-remove';
          remove.setAttribute('aria-label', 'Убрать категорию ' + option.name);
          remove.textContent = '×';
          remove.addEventListener('click', () => { choose(option.box, false); input.focus(); });
          chip.append(remove);
          chips.append(chip);
        }
        if (!selected.length) chips.textContent = picker.hasAttribute('data-policy-picker') ? 'Контроль всех категорий' : 'Категории не выбраны';
        reset.hidden = !selected.length;
      };
      input.addEventListener('input', () => {
        const query = input.value.trim().toLocaleLowerCase('ru');
        for (const group of groups) {
          const groupName = group.querySelector('[data-picker-group-name]').textContent.toLocaleLowerCase('ru');
          const matching = options.filter(option => group.contains(option.node));
          for (const option of matching) {
            const key = (option.name + ' ' + option.box.value + ' ' + groupName).toLocaleLowerCase('ru');
            option.node.hidden = !key.includes(query);
          }
          group.hidden = matching.every(option => option.node.hidden);
        }
        picker.querySelector('[data-picker-empty]').hidden = groups.some(group => !group.hidden);
      });
      picker.addEventListener('mice:add-picker-option', event => {
        const category = event.detail;
        let group = groups.find(node => node.querySelector('[data-picker-group-name]').textContent.trim() === category.group);
        if (!group) {
          group = document.createElement('div');
          group.className = 'policy-category-group';
          group.setAttribute('data-picker-group', '');
          const heading = document.createElement('div');
          heading.className = 'policy-category-group-name';
          heading.setAttribute('data-picker-group-name', '');
          heading.textContent = category.group;
          group.append(heading);
          picker.querySelector('[data-picker-empty]').before(group);
          groups.push(group);
        }
        const node = document.createElement('div');
        node.className = 'native-category-option';
        const label = document.createElement('label');
        label.className = 'policy-category-option';
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.name = 'labels';
        box.value = category.id;
        const title = document.createElement('span');
        title.className = 'policy-category-option-title';
        title.textContent = category.name;
        const code = document.createElement('code');
        code.className = 'policy-category-code';
        code.textContent = category.id;
        label.append(box, title, code);
        node.append(label);
        group.append(node);
        options.push({node, box, name: category.name});
        input.value = '';
        input.dispatchEvent(new Event('input'));
        choose(box, true);
      });
      selection.hidden = search.hidden = false;
      reset.addEventListener('click', () => {
        options.forEach(option => option.box.checked = false);
        picker.dispatchEvent(new Event('change', {bubbles: true}));
        input.focus();
      });
      picker.addEventListener('change', event => {
        if (event.target.type === 'checkbox' && event.target.checked && !picker.hasAttribute('data-policy-picker')) {
          options.forEach(option => {
            if ((event.target.value === 'NORMAL' && option.box !== event.target) ||
                (event.target.value !== 'NORMAL' && option.box.value === 'NORMAL')) option.box.checked = false;
          });
        }
        update();
      });
      update();
    });
    document.querySelectorAll('[data-policy-summary]').forEach(summary => {
      if (summary.dataset.ready) return;
      summary.dataset.ready = 'true';
      const form = summary.closest('form');
      const update = () => {
        const categories = [...form.querySelectorAll('[name="categories"]:checked')].map(box => box.parentElement.querySelector('[data-picker-name]').textContent.trim());
        const mode = form.querySelector('[name="category_match"]:checked');
        summary.textContent = (categories.length ? categories.join(mode && mode.value === 'all' ? ' И ' : ' ИЛИ ') : 'Все категории') +
          (form.querySelector('[name="risk_mode"]:checked')?.value === 'category' ? ' · Без фильтра по риску' : ' · Риск каждого срабатывания ≥ ' + form.elements.min_risk.value) + ' · Число срабатываний ≥ ' + form.elements.min_count.value;
      };
      form.addEventListener('input', update); form.addEventListener('change', update); update();
    });
    document.querySelectorAll('[data-recipient-list]').forEach(list => {
      if (list.dataset.ready) return;
      list.dataset.ready = 'true';
      const search = list.querySelector('[data-recipient-search]');
      if (!search) return;
      search.closest('label').hidden = false;
      search.addEventListener('input', () => {
        const text = search.value.toLowerCase();
        list.querySelectorAll('[data-recipient]').forEach(row => row.hidden = !row.textContent.toLowerCase().includes(text));
      });
    });
    document.querySelectorAll('[data-tabs]').forEach(group => {
      if (group.dataset.ready) return;
      group.dataset.ready = 'true';
      const buttons = [...group.querySelectorAll('[data-tab]')].filter(button => button.closest('[data-tabs]') === group);
      const scrollPositions = new Map();
      const activate = button => {
        if (group.hasAttribute('data-category-tabs')) {
          const tab = group.closest('form')?.elements.editor_tab;
          if (tab) tab.value = button.dataset.tab.split('-').pop();
        }
        buttons.forEach(item => {
          const panel = document.getElementById(item.dataset.tab);
          if (panel && !panel.hidden) scrollPositions.set(panel.id, panel.scrollTop);
        });
        buttons.forEach(item => {
          const selected = item === button;
          item.setAttribute('aria-selected', String(selected));
          item.tabIndex = selected ? 0 : -1;
          item.classList.toggle('selected', selected);
          const panel = document.getElementById(item.dataset.tab);
          if (panel) {
            panel.hidden = !selected;
            if (selected) panel.scrollTop = scrollPositions.get(panel.id) || 0;
            panel.dispatchEvent(new Event('mice:tab'));
          }
        });
      };
      buttons.forEach((button, index) => {
        button.addEventListener('click', () => activate(button));
        button.addEventListener('keydown', event => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
          event.preventDefault();
          const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 :
            (index + (event.key === 'ArrowRight' ? 1 : -1) + buttons.length) % buttons.length;
          activate(buttons[next]); buttons[next].focus({preventScroll:true});
        });
      });
      group.addEventListener('invalid', event => {
        const panel = event.target.closest('[role="tabpanel"]');
        const button = panel && buttons.find(item => item.dataset.tab === panel.id);
        if (button) activate(button);
        const details = event.target.closest('details');
        if (details) details.open = true;
      }, true);
      if (buttons.length) {
        const error = [...group.querySelectorAll('.errorlist')].find(item => !item.closest('[data-deleted]'));
        const errorPanel = error && error.closest('[role="tabpanel"]');
        activate(buttons.find(button => errorPanel && button.dataset.tab === errorPanel.id) || buttons.find(button => button.dataset.tab === group.dataset.initialTab) || buttons[0]);
      }
    });
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
})();
document.addEventListener('click', event => {
  if (event.target.closest('#ocr-copy')) {
    navigator.clipboard.writeText(document.getElementById('ocr-result').value);
  }
  if (event.target.closest('#ocr-download')) {
    const url = URL.createObjectURL(new Blob([document.getElementById('ocr-result').value], {type:'text/plain;charset=utf-8'}));
    const link = document.createElement('a'); link.href = url; link.download = 'ocr.txt'; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  const link = event.target.closest('[data-resource-link]');
  if (!link) return;
  const details = document.getElementById(link.hash.slice(1));
  if (details) details.open = true;
});
document.addEventListener('change', event => {
  if (event.target.id === 'ocr-preview-page') {
    document.getElementById('ocr-original').src = event.target.dataset.preview + '&page=' + encodeURIComponent(event.target.value);
  }
});

// Open the real detail link from non-interactive cells, including HTMX swaps.
// Keep native link keyboard/context-menu behaviour and independent row actions.
document.addEventListener('click', event => {
  if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  if (!(event.target instanceof Element)) return;
  const row = event.target.closest('tr[data-open-row]');
  if (!row || event.target.closest('a, button, input, select, textarea, label, summary, form, [role="button"], [contenteditable], [data-row-action]')) return;
  const selection = window.getSelection();
  if (selection && !selection.isCollapsed && (row.contains(selection.anchorNode) || row.contains(selection.focusNode))) return;
  const link = row.querySelector('a[data-row-link]');
  if (link) link.click();
});
