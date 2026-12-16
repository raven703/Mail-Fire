(() => {
  function initializeRuleGroups() {
  const board = document.querySelector('[data-group-editor]');
  if (!board || board.dataset.groupsReady) return;
  const form = board.closest('form');
  const embedded = board.hasAttribute('data-group-embedded');
  const trialForm = embedded ? document.getElementById('category-trial-form') : null;
  const groups = JSON.parse(form.elements.groups.value);
  const rules = JSON.parse(board.dataset.rules);
  const documentGroup = group => group.scope === 'document';
  const layoutError = board.dataset.groupLayoutError || '';
  const groupCount = form.querySelector('[data-group-count]');
  const serialize = () => {
    form.elements.groups.value = JSON.stringify(groups);
    if (groupCount) groupCount.textContent = '(' + groups.length + ')';
  };
  const submitters = [...board.querySelectorAll('button[name="action"]')];
  const root = board.querySelector('[data-groups]');
  if (!embedded) for (const group of groups) group.rules = group.rules.filter(id => rules.some(rule => rule.id === id));
  const status = board.querySelector('[data-group-status]');
  const kinds = {keywords: 'Ключевые слова', regex: 'Regex', reference: 'Эталоны', native: 'Встроенный детектор', visual: 'Визуальный детектор', semantic: 'Семантический поиск', ml: 'ML', horizon: 'Horizon', llm: 'LLM'};
  let drag = null;
  const independentKinds = new Set(['keywords', 'regex', 'reference', 'native', 'semantic']);

  function independentField(row) {
    const field = row.querySelector('[data-independent-detection] input[type="checkbox"]');
    const kind = row.querySelector('[name$="-kind"]');
    return field && !field.disabled && independentKinds.has(kind?.value) ? field : null;
  }
  function draftId(row) {
    const id = row.querySelector('[name$="-id"]');
    const title = row.querySelector('[name$="-title"]');
    return id?.value || (title ? 'draft:' + title.name.slice(0, -6) : '');
  }

  function draftRows() {
    return [...form.querySelectorAll('[data-rule-formset] .category-rule-form')].flatMap(row => {
      const field = suffix => row.querySelector('[name$="-' + suffix + '"]');
      const id = field('id'), title = field('title'), kind = field('kind');
      if (!title || !kind || field('DELETE')?.checked || (!id?.value && !title.value.trim())) return [];
      const independent = independentField(row);
      return [{id: draftId(row), title: title.value || kind.value,
        kind: kind.value, enabled: Boolean(field('enabled')?.checked),
        independent_detection: Boolean(independent?.checked), independent_available: Boolean(independent)}];
    });
  }
  function syncRules(force = false) {
    if (!embedded) return false;
    const next = draftRows();
    const before = JSON.stringify(rules);
    if (!force && before === JSON.stringify(next)) return false;
    rules.splice(0, rules.length, ...next);
    for (const group of groups) {
      // Retain assignment of disabled rules so re-enabling restores it.
      group.rules = group.rules.filter(id => next.some(r => r.id === id));
    }
    const left = groups[0];
    for (const rule of next) {
      if (!groups.some(g => g.rules.includes(rule.id))) left.rules.push(rule.id);
    }
    return true;
  }
  function revealGroups() {
    const panel = board.closest('[role="tabpanel"]');
    if (panel) form.querySelector('[data-tab="' + panel.id + '"]')?.click();
  }
  function groupProblem() {
    if (layoutError) return layoutError;
    if (groups.length !== 2 || groups[0].role !== 'context' || groups[1].role !== 'neural')
      return 'Необходимы две фиксированные группы.';
    const all = embedded ? draftRows() : rules;
    if (all.some(r => r.enabled && !groups.some(g => g.rules.includes(r.id))))
      return 'Распределите все включённые правила по группам.';
    for (const group of groups.filter(g => g.mode === 'priority')) {
      const whole = group.legacy_priority === true;
      const active = all.filter(rule => rule.enabled && group.rules.includes(rule.id)).map(rule => rule.id);
      if ((!whole && group.rules.length !== 2) || !active.includes(group.leader) ||
          !active.includes(group.supporter) || group.leader === group.supporter)
        return 'Для приоритетной группы выберите два разных включённых правила.';
      const thresholds = [group.lower, group.upper, group.support_threshold];
      if (!whole) thresholds.push(group.llm_threshold);
      if (!thresholds.every(n => Number.isFinite(n) && n >= (whole ? 0 : Number.MIN_VALUE) && n <= 1) ||
          group.lower > group.upper || (!whole && group.llm && !group.llm_criterion?.trim()))
        return 'Проверьте пороги и критерий LLM в приоритетной группе.';
    }
    return '';
  }
  function trialAllowed() {
    // A trial uses persisted rule configuration. Do not silently run new or
    // removed/changed rules against a different saved configuration.
    if (!embedded) return true;
    return !rulesChanged && !groups.some(g => g.rules.some(id => id.startsWith('draft:')));
  }
  let rulesChanged = board.hasAttribute('data-group-draft-unsaved');
  function refreshFromForm() {
    if (syncRules()) render();
    serialize();
  }

  function element(tag, text = '', className = '') {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function button(label, action) {
    const node = element('button', label);
    node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }

  function field(parent, label, input) {
    const wrapper = element('label');
    wrapper.append(element('span', label), input);
    parent.append(wrapper);
  }

  function select(parent, label, values, current, onChange) {
    const node = element('select');
    for (const [value, title] of values) node.add(new Option(title, value, false, value === current));
    node.addEventListener('change', () => onChange(node.value));
    field(parent, label, node);
    return node;
  }

  function input(parent, label, group, key, type, fallback) {
    const node = element(type === 'textarea' ? 'textarea' : 'input');
    if (type !== 'textarea') node.type = type;
    if (type === 'number') {
      node.min = '0';
      node.max = '1';
      node.step = 'any';
    }
    if (group[key] == null || (type === 'textarea' && typeof group[key] !== 'string')) group[key] = fallback;
    if (type === 'checkbox') node.checked = group[key];
    else node.value = group[key];
    node.addEventListener('input', () => {
      group[key] = type === 'checkbox' ? node.checked : type === 'number' ? node.valueAsNumber : node.value;
    });
    field(parent, label, node);
    return node;
  }

  function endDrag() {
    drag = null;
    delete root.dataset.dragging;
    root.querySelectorAll('.group-drop-active').forEach(node => node.classList.remove('group-drop-active'));
  }

  function handle(kind, item, label, preview) {
    const node = element('span', '⠿', 'group-grip');
    node.setAttribute('aria-hidden', 'true');
    node.title = label;
    node.draggable = true;
    node.addEventListener('dragstart', event => {
      drag = {kind, item};
      root.dataset.dragging = kind;
      event.dataTransfer.setData('text/plain', label);
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setDragImage(preview, 14, 14);
    });
    node.addEventListener('dragend', endDrag);
    return node;
  }

  function target(node, kind, accepts, drop) {
    node.dataset.dropKind = kind;
    node.addEventListener('dragover', event => {
      if (!drag || drag.kind !== kind || !accepts(drag.item)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = 'move';
      node.classList.add('group-drop-active');
    });
    node.addEventListener('dragleave', event => {
      if (!node.contains(event.relatedTarget)) node.classList.remove('group-drop-active');
    });
    node.addEventListener('drop', event => {
      if (!drag || drag.kind !== kind || !accepts(drag.item)) return;
      event.preventDefault();
      event.stopPropagation();
      const item = drag.item;
      endDrag();
      drop(item);
    });
  }

  function detectorRoles(settings, group, members, labels, validate) {
    const choices = other => [['', labels[2]], ...members.filter(rule => rule.id !== other)
      .map(rule => [rule.id, rule.title])];
    const visibleChoice = key => members.some(rule => rule.id === group[key]) ? group[key] : '';
    const refresh = () => {
      for (const [node, key, other] of [[leader, 'leader', 'supporter'], [supporter, 'supporter', 'leader']]) {
        node.replaceChildren(...choices(group[other]).map(([value, title]) =>
          new Option(title, value, false, value === visibleChoice(key))));
      }
      validate();
    };
    const leader = select(settings, labels[0], choices(group.supporter), visibleChoice('leader'),
      value => { group.leader = value; refresh(); });
    const supporter = select(settings, labels[1], choices(group.leader), visibleChoice('supporter'),
      value => { group.supporter = value; refresh(); });
  }

  function priority(settings, group) {
    detectorRoles(settings, group, rules.filter(rule => rule.enabled && group.rules.includes(rule.id)),
      ['Ведущее правило', 'Подтверждающее правило', 'Выберите правило'], serialize);
    input(settings, 'Нижний порог ведущего', group, 'lower', 'number', 0.55);
    input(settings, 'Порог сильного сигнала ведущего', group, 'upper', 'number', 0.85);
    input(settings, 'Порог подтверждения', group, 'support_threshold', 'number', 0.55);
    if (group.legacy_priority) {
      settings.append(element('p', 'Сохранена прежняя логика ведущего детектора на целом документе.', 'muted'));
      return;
    }
    if (!group.strong_action) group.strong_action = 'review';
    select(settings, 'Действие при сильном одиночном сигнале', [
      ['incident', 'Считать находкой'], ['review', 'Отправить на проверку'],
      ['diagnostic', 'Только записать результат']
    ], group.strong_action, value => { group.strong_action = value; });
    const details = element('div', '', 'group-settings-grid');
    details.hidden = !group.llm;
    const llm = input(settings, 'Передать спорный результат настроенной LLM для окончательной оценки', group, 'llm', 'checkbox', false);
    llm.addEventListener('change', () => { details.hidden = !llm.checked; });
    settings.append(details);
    input(details, 'Критерий оценки LLM', group, 'llm_criterion', 'textarea', '').maxLength = 2000;
    input(details, 'Порог решения LLM', group, 'llm_threshold', 'number', 0.75);
  }

  // Shared visual row for ordinary groups and the two-stage threat board.
  function ruleCard(rule) {
    const card = element('article', '', 'group-rule-card');
    const title = element('div', '', 'group-rule-title');
    const info = element('div');
    info.append(element('strong', rule.title), element('small', kinds[rule.kind] || rule.kind, 'group-rule-kind'));
    title.append(handle('rule', rule, 'Перетащить правило «' + rule.title + '»', card), info);
    card.append(title);
    if (!rule.enabled) card.append(element('small', 'Выключено'));
    return card;
  }

  function independentSwitch(rule) {
    const available = embedded && rule.independent_available && !layoutError;
    const checked = rule.independent_detection === true && independentKinds.has(rule.kind);
    const node = button('', () => {
      if (!available) return;
      const row = [...form.querySelectorAll('[data-rule-formset] .category-rule-form')]
        .find(item => draftId(item) === rule.id);
      const field = row && independentField(row);
      if (!field || row.querySelector('[name$="-DELETE"]')?.checked ||
          !row.querySelector('[name$="-enabled"]')?.checked) return;
      const restoreFocus = document.activeElement === node;
      field.checked = !field.checked;
      // The formset is the only source of truth; normal change handlers mark
      // the draft dirty, refresh the board and prevent a stale trial run.
      field.dispatchEvent(new Event('change', {bubbles: true}));
      if (restoreFocus) [...root.querySelectorAll('[data-independent-rule]')]
        .find(item => item.dataset.independentRule === rule.id)?.focus();
    });
    node.className = 'group-independent-switch';
    node.dataset.independentRule = rule.id;
    node.setAttribute('role', 'switch');
    node.setAttribute('aria-checked', String(checked));
    node.setAttribute('aria-label', 'Самостоятельное обнаружение: ' + rule.title);
    node.disabled = !available;
    node.title = !independentKinds.has(rule.kind) ? 'Самостоятельное обнаружение недоступно для этого типа правила' :
      checked ? 'Самостоятельное обнаружение включено. Нейросетевое подтверждение не требуется.' :
        'Самостоятельное обнаружение выключено. Действует логика группы.';
    node.append(independentIcon());
    return node;
  }

  function orderButtons(card, group, rule, move) {
    const controls = element('div', '', 'group-rule-order');
    const up = button('↑', () => move(-1));
    const down = button('↓', () => move(1));
    for (const [node, label] of [[up, 'Переместить выше'], [down, 'Переместить ниже']]) {
      node.title = label;
      node.setAttribute('aria-label', label + ': ' + rule.title);
    }
    const active = group.rules.filter(id => rules.some(r => r.id === id && r.enabled));
    up.disabled = active[0] === rule.id;
    down.disabled = active[active.length - 1] === rule.id;
    if (group.role === 'context' || independentKinds.has(rule.kind)) controls.append(independentSwitch(rule));
    controls.append(up, down);
    card.append(controls);
    return up.disabled ? down : up;
  }

  function placeOrdinary(rule, destination, before = null) {
    if (layoutError || (before && before.id === rule.id)) return;
    for (const group of groups) group.rules = group.rules.filter(id => id !== rule.id);
    const index = before ? destination.rules.indexOf(before.id) : -1;
    destination.rules.splice(index < 0 ? destination.rules.length : index, 0, rule.id);
    render({rule: rule.id});
  }

  function render(focus = {}) {
    root.replaceChildren();
    const grid = element('div', '', 'group-board-grid staged-board');
    root.append(grid);
    let focusNode;
    for (const [i, group] of groups.entries()) {
      const column = element('section', '', 'group-board-card group-stage-column');
      column.dataset.stage = group.role;
      const heading = element('div', '', 'group-card-heading');
      heading.append(stageIcon(Boolean(i)), element('h2', i ? '2. Нейросетевое обнаружение' : '1. Подготовка контекста'));
      const members = group.rules.map(id => rules.find(rule => rule.id === id)).filter(rule => rule?.enabled);
      column.append(heading);
      if (group.role === 'context') {
        const count = members.filter(rule => independentKinds.has(rule.kind) && rule.independent_detection === true).length;
        const summary = element('div', '', 'group-independent-summary');
        summary.dataset.independentCount = '';
        summary.title = 'Учитываются включённые правила с параметром самостоятельного обнаружения. Логика группы и политика безопасности действуют отдельно.';
        summary.append(independentIcon(), element('span', `Самостоятельное обнаружение: ${count} из ${members.length} правил`));
        column.append(summary);
      }
      column.append(element('p', i ? 'Оценка содержания и подтверждение' :
        'Выбор контекста и самостоятельное обнаружение по настройкам правил', 'muted'));
      grid.append(column);
      const list = element('div', '', 'group-rule-list');
      column.append(list);
      for (const rule of members) {
        const card = ruleCard(rule);
        const orderFocus = orderButtons(card, group, rule, delta => {
          if (layoutError) return;
          const index = members.indexOf(rule);
          const neighbor = members[index + delta];
          if (!neighbor) return;
          const a = group.rules.indexOf(rule.id), b = group.rules.indexOf(neighbor.id);
          [group.rules[a], group.rules[b]] = [group.rules[b], group.rules[a]];
          render({rule: rule.id});
        });
        target(card, 'rule', source => !layoutError && source.id !== rule.id, source => placeOrdinary(source, group, rule));
        list.append(card);
        if (focus.rule === rule.id) focusNode = orderFocus.disabled ? card.querySelector('.group-grip') : orderFocus;
      }
      const drop = element('div', members.length ? 'Перетащите правило сюда' : 'Нет активных правил — перетащите сюда', 'group-rule-drop');
      column.append(drop);
      target(column, 'rule', rule => !layoutError && !group.rules.includes(rule.id), rule => placeOrdinary(rule, group));
      target(drop, 'rule', rule => !layoutError && group.rules[group.rules.length - 1] !== rule.id, rule => placeOrdinary(rule, group));
      const settings = element('div', '', 'group-card-settings');
      column.append(settings);
      if (group.role === 'context') {
        input(settings, 'Только подготовка контекста (без находки по логике группы)', group, 'context_only', 'checkbox', true);
      }
      if (documentGroup(group)) settings.append(element('p', 'Область анализа: целый документ (сохранённая настройка)', 'muted'));
      const logic = select(settings, 'Логика обнаружения', [['any', 'Любое правило (OR)'], ['all', 'Все правила (AND)'],
        ['priority', 'Приоритетное обнаружение']], group.mode, value => {
        group.mode = value;
        render({group});
      });
      if (group.mode === 'priority') priority(settings, group);
      if (focus.group === group) focusNode = logic;
    }
    if (focusNode) focusNode.focus();
    updateActions();
  }

    function independentIcon() {
      const ns = 'http://www.w3.org/2000/svg';
      const svg = document.createElementNS(ns, 'svg');
      for (const [k, v] of Object.entries({viewBox: '0 0 24 24', width: '20', height: '20',
        fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round',
        'stroke-linejoin': 'round', 'aria-hidden': 'true', class: 'group-stage-icon'})) svg.setAttribute(k, v);
      const frame = document.createElementNS(ns, 'rect');
      for (const [k, v] of Object.entries({x: '2', y: '2', width: '20', height: '20', rx: '4'})) frame.setAttribute(k, v);
      const letter = document.createElementNS(ns, 'path');
      letter.setAttribute('d', 'M7.5 17 L12 7 L16.5 17 M9.1 13.5 H14.9');
      svg.append(frame, letter);
      return svg;
    }

    function stageIcon(neuralStage) {
      const ns = 'http://www.w3.org/2000/svg';
      const svg = document.createElementNS(ns, 'svg');
      for (const [k, v] of Object.entries({viewBox: '0 0 24 24', width: '20', height: '20',
        fill: 'none', stroke: 'currentColor', 'stroke-width': '2', 'stroke-linecap': 'round',
        'stroke-linejoin': 'round', 'aria-hidden': 'true', class: 'group-stage-icon'})) svg.setAttribute(k, v);
      const paths = neuralStage ? [
        'M12 18V5', 'M15 13a4.17 4.17 0 0 1-3-4 4.17 4.17 0 0 1-3 4',
        'M17.598 6.5A3 3 0 1 0 12 5a3 3 0 1 0-5.598 1.5',
        'M17.997 5.125a4 4 0 0 1 2.526 5.77',
        'M18 18a4 4 0 0 0 2-7.5', 'M7 16a4 4 0 0 1-3.998-3.875',
        'M6.003 5.125a4 4 0 0 0-2.526 5.77',
        'M12 18a4 4 0 0 0 4 4', 'M12 18a4 4 0 0 1-4 4',
        'M16 22v-3', 'M8 22v-3', 'M20 18h2', 'M2 18h2'
      ] : [
        'M4 7V5a1 1 0 0 1 1-1h2', 'M17 4h2a1 1 0 0 1 1 1v2',
        'M20 17v2a1 1 0 0 1-1 1h-2', 'M7 20H5a1 1 0 0 1-1-1v-2',
        'M7 8h10', 'M7 12h10', 'M7 16h6'
      ];
      for (const d of paths) {
        const path = document.createElementNS(ns, 'path');
        path.setAttribute('d', d);
        svg.append(path);
      }
      return svg;
    }
  function updateActions() {
    const error = groupProblem();
    status.textContent = error;
    submitters.forEach(node => { node.disabled = Boolean(error) ||
      (node.value === 'trial' && !trialAllowed()); });
    serialize();
  }
  function renderBoard() {
    render();
    updateActions();
  }
  if (embedded) {
    const rulesPanel = form.querySelector('[data-rule-formset]');
    for (const event of ['input', 'change']) {
      rulesPanel?.addEventListener(event, () => {
        rulesChanged = true;
        refreshFromForm();
        updateActions();
      });
    }
    form.addEventListener('input', event => {
      if (event.target.closest('[data-group-editor], [data-rule-formset]')) return;
      if (event.target.matches('input, select, textarea')) {
        rulesChanged = true;
        updateActions();
      }
    });
    // The formset's controls are the source of truth even after an invalid POST.
    syncRules(true);
  }
  board.addEventListener('input', updateActions);
  board.addEventListener('change', updateActions);
  board.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.closest('.group-trial') &&
        event.target.matches('input:not([type="file"]), select')) event.preventDefault();
  });
  function submitGroups(event) {
    // Implicit Enter submission must neither save the editor from a trial
    // control nor start analysis without the explicit trial button.
    if ((event.currentTarget === trialForm && event.submitter?.value !== 'trial') ||
        (embedded && event.currentTarget === form &&
         document.activeElement?.closest('.group-trial'))) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    refreshFromForm();
    const isTrial = event.currentTarget === trialForm || event.submitter?.value === 'trial';
    if (Boolean(groupProblem()) || (isTrial && !trialAllowed())) {
      event.preventDefault();
      event.stopImmediatePropagation();
      revealGroups();
      if (isTrial && !trialAllowed()) status.textContent = 'Сначала сохраните изменения категории и правил.';
      else updateActions();
      return;
    }
    serialize();
    if (event.currentTarget === trialForm) trialForm.elements.groups.value = form.elements.groups.value;
  }
  form.addEventListener('submit', submitGroups, true);
  trialForm?.addEventListener('submit', submitGroups, true);
  renderBoard();
  board.dataset.groupsReady = 'true';
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initializeRuleGroups);
  else initializeRuleGroups();
  document.addEventListener('htmx:afterSettle', initializeRuleGroups);
})();
