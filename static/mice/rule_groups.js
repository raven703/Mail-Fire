(() => {
  function initializeRuleGroups() {
  const form = document.getElementById('rule-group-editor');
  if (!form || form.dataset.groupsReady) return;
  const groups = JSON.parse(form.elements.groups.value);
  const rules = JSON.parse(form.dataset.rules);
  const serialize = () => { form.elements.groups.value = JSON.stringify(groups); };
  const submitters = [...form.querySelectorAll('button[name="action"]')];
  const root = form.querySelector('[data-groups]');
  for (const group of groups) group.rules = group.rules.filter(id => rules.some(rule => rule.id === id));
  const mergePanel = form.querySelector('[data-group-merge]');
  const status = form.querySelector('[data-group-status]');
  let drag = null;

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
      node.min = '0.01';
      node.max = '1';
      node.step = 'any';
    }
    if (group[key] == null) group[key] = fallback;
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
      const item = drag.item;
      endDrag();
      drop(item);
    });
  }

  function moveRule(rule, destination) {
    for (const group of groups) group.rules = group.rules.filter(id => id !== rule.id);
    if (destination) destination.rules.push(rule.id);
    status.textContent = destination ? 'Правило перемещено в группу «' + destination.title + '».' :
      'Правило перемещено в блок «Без группы».';
    render({rule: rule.id});
  }

  function moveGroup(group, before) {
    if (group === before) return;
    groups.splice(groups.indexOf(group), 1);
    groups.splice(before ? groups.indexOf(before) : groups.length, 0, group);
    status.textContent = 'Группа «' + group.title + '» перемещена.';
    render({group});
  }

  function openMerge(source, destination) {
    if (source === destination) return;
    mergePanel.hidden = false;
    mergePanel.replaceChildren(
      element('h2', 'Объединить группы'),
      element('p', 'Правила из «' + source.title + '» перейдут в «' + destination.title + '».')
    );
    let mode = source.mode === destination.mode && source.mode !== 'priority' ? source.mode : '';
    const choice = select(mergePanel, 'Логика объединённой группы', [
      ['', 'Выберите логику'], ['any', 'Любое правило (OR)'], ['all', 'Все правила (AND)']
    ], mode, value => {
      mode = value;
      apply.disabled = !mode;
    });
    if (source.mode === 'priority' || destination.mode === 'priority') {
      mergePanel.append(element('p', 'При объединении действуют выбранные OR или AND. Приоритетные настройки группы сбросятся.'));
    }
    const actions = element('div', '', 'group-board-actions');
    const apply = button('Объединить', () => {
      const index = groups.indexOf(destination);
      const merged = {title: destination.title, mode, rules: [...destination.rules, ...source.rules]};
      groups[index] = merged;
      groups.splice(groups.indexOf(source), 1);
      status.textContent = 'Группы объединены в «' + merged.title + '».';
      render({group: merged});
    });
    apply.disabled = !mode;
    actions.append(apply, button('Отмена', () => render({group: destination})));
    mergePanel.append(actions);
    choice.focus();
  }

  function priority(settings, group) {
    const choices = [['', 'Выберите правило'], ...rules.filter(rule => group.rules.includes(rule.id))
      .map(rule => [rule.id, rule.title])];
    select(settings, 'Ведущее правило', choices, group.leader, value => { group.leader = value; });
    select(settings, 'Подтверждающее правило', choices, group.supporter, value => { group.supporter = value; });
    input(settings, 'Нижний порог ведущего', group, 'lower', 'number', 0.55);
    input(settings, 'Порог сильного сигнала ведущего', group, 'upper', 'number', 0.85);
    input(settings, 'Порог подтверждения', group, 'support_threshold', 'number', 0.55);
    if (!group.strong_action) group.strong_action = 'review';
    select(settings, 'Действие при сильном одиночном сигнале', [
      ['incident', 'Достаточно для инцидента'], ['review', 'Отправить на проверку'],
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

  function render(focus = {}) {
    root.replaceChildren();
    mergePanel.hidden = true;
    const unassigned = rules.filter(rule => !groups.some(group => group.rules.includes(rule.id)));
    const destinations = [['', 'Без группы'], ...groups.map((group, i) => [String(i), group.title])];
    let focusNode;
    function ruleList(parent, members, group) {
      const current = group ? String(groups.indexOf(group)) : '';
      const list = element('div', '', 'group-rule-list');
      parent.append(list);
      for (const rule of members) {
        const card = element('article', '', 'group-rule-card');
        const title = element('div', '', 'group-rule-title');
        title.append(handle('rule', rule, 'Перетащить правило «' + rule.title + '»', card), element('strong', rule.title));
        card.append(title);
        if (!rule.enabled) card.append(element('small', 'Выключено'));
        const actions = element('details', '', 'group-rule-actions');
        const menu = element('summary', 'Переместить');
        menu.setAttribute('aria-label', 'Переместить правило «' + rule.title + '»');
        actions.append(menu);
        const destination = select(actions, 'Группа', destinations, current,
          value => moveRule(rule, value === '' ? null : groups[Number(value)]));
        destination.dataset.groupOptions = '';
        card.append(actions);
        list.append(card);
        if (focus.rule === rule.id) focusNode = menu;
      }
    }

    const grid = element('div', '', 'group-board-grid');
    root.append(grid);
    for (const [index, group] of groups.entries()) {
      const slot = element('div', '', 'group-board-slot');
      const reorder = element('div', 'Вставить группу здесь', 'group-drop-position');
      slot.append(reorder);
      target(reorder, 'group', source => source !== group, source => moveGroup(source, group));
      const card = element('section', '', 'group-board-card');
      slot.append(card);
      grid.append(slot);
      const heading = element('div', '', 'group-card-heading');
      const title = element('h2', group.title);
      heading.append(handle('group', group, 'Перетащить группу «' + group.title + '»', card), title);
      heading.append(element('span', {any: 'OR', all: 'AND', priority: 'Приоритет'}[group.mode], 'group-mode-tag'));
      card.append(heading);
      ruleList(card, rules.filter(rule => group.rules.includes(rule.id)), group);
      const rulesDrop = element('div', 'Перетащите правило сюда', 'group-rule-drop');
      card.append(rulesDrop);
      target(card, 'rule', rule => !group.rules.includes(rule.id), rule => moveRule(rule, group));
      const mergeDrop = element('div', 'Перетащите группу сюда, чтобы объединить', 'group-merge-drop');
      if (groups.length > 1) {
        card.append(mergeDrop);
        target(mergeDrop, 'group', source => source !== group, source => openMerge(source, group));
      }
      const settings = element('details', '', 'group-card-settings');
      const settingsLabel = element('summary', 'Настройки группы');
      settings.append(settingsLabel);
      card.append(settings);
      if (focus.group === group) focusNode = settingsLabel;
      const titleInput = input(settings, 'Название группы', group, 'title', 'text', 'Группа');
      titleInput.maxLength = 160;
      titleInput.addEventListener('input', () => { title.textContent = titleInput.value; });
      titleInput.addEventListener('blur', () => {
        Array.from(root.querySelectorAll('[data-group-options]')).forEach(node => {
          const option = Array.from(node.options).find(item => item.value === String(index));
          if (option) option.textContent = titleInput.value;
        });
      });
      select(settings, 'Логика', [['any', 'Любое правило (OR)'], ['all', 'Все правила (AND)'],
        ['priority', 'Приоритетное обнаружение']], group.mode, value => {
        group.mode = value;
        render({group, open: true});
      });
      if (group.mode === 'priority') priority(settings, group);
      if (focus.group === group && focus.open) settings.open = true;

      const actions = element('div', '', 'group-board-actions');
      if (index > 0) actions.append(button('Раньше', () => moveGroup(group, groups[index - 1])));
      if (index < groups.length - 1) actions.append(button('Позже', () => moveGroup(group, groups[index + 2])));
      if (groups.length > 1) {
        const mergeSelect = select(actions, 'Объединить с группой', [['', 'Выберите группу'],
          ...destinations.filter(([value]) => value !== '' && value !== String(index))], '', value => {
          if (value !== '') openMerge(group, groups[Number(value)]);
        });
        mergeSelect.dataset.groupOptions = '';
      }
      actions.append(button('Удалить группу', () => {
        groups.splice(index, 1);
        status.textContent = 'Группа удалена. Её правила перемещены в блок «Без группы».';
        render();
        add.focus();
      }));
      settings.append(actions);
    }

    const pool = element('section', '', 'group-board-card group-board-pool');
    pool.append(element('h2', 'Правила без группы'));
    grid.append(pool);
    ruleList(pool, unassigned, null);
    pool.append(element('div', 'Перетащите сюда правило из группы', 'group-rule-drop'));
    target(pool, 'rule', rule => groups.some(group => group.rules.includes(rule.id)), rule => moveRule(rule, null));
    const last = element('div', 'Переместить группу в конец', 'group-drop-position group-drop-end');
    grid.append(last);
    target(last, 'group', source => groups[groups.length - 1] !== source, source => moveGroup(source, null));
    if (focusNode) focusNode.focus();
  }

  if (form.dataset.threat) {
    const models = JSON.parse(form.dataset.llmModels);
    const [context, neural] = groups;
    const kinds = {keywords: 'Ключевые слова', regex: 'Regex', ml: 'ML', horizon: 'Horizon', llm: 'LLM'};
    const accepts = (group, rule) => group === context ? ['keywords', 'regex'].includes(rule.kind) :
      ['ml', 'horizon', 'llm'].includes(rule.kind);
    const save = form.querySelector('[value="save"]');
    const active = () => rules.filter(r => neural.rules.includes(r.id) && r.enabled);
    function validate() {
      const members = active();
      let error = '';
      if (!members.length) error = 'Добавьте хотя бы одно включённое нейросетевое правило.';
      else if (rules.some(r => r.enabled && !groups.some(g => g.rules.includes(r.id))))
        error = 'Есть включённые правила неподдерживаемого типа.';
      else if (neural.mode === 'priority') {
        if (members.length !== 2 || neural.leader === neural.supporter ||
            !members.some(r => r.id === neural.leader) || !members.some(r => r.id === neural.supporter))
          error = 'Выберите два включённых детектора.';
        else if (!(neural.llm_criterion || "").trim()) error = 'Укажите критерий оценки LLM.';
        else if (![neural.lower, neural.upper, neural.support_threshold, neural.llm_threshold]
            .every(n => Number.isFinite(n) && n > 0 && n <= 1) || neural.lower > neural.upper)
          error = 'Проверьте пороги обнаружения.';
      }
      submitters.forEach(node => { node.disabled = Boolean(error); });
      serialize();
      status.textContent = error;
      return !error;
    }
    function place(rule, group, before = null) {
      if (!accepts(group, rule)) return;
      for (const g of groups) g.rules = g.rules.filter(id => id !== rule.id);
      const index = before ? group.rules.indexOf(before.id) : -1;
      group.rules.splice(index < 0 ? group.rules.length : index, 0, rule.id);
      renderThreat(rule.id);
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
    function renderThreat(focusId) {
      root.replaceChildren();
      const grid = element('div', '', 'group-board-grid threat-board');
      root.append(grid);
      let focusNode;
      for (const [i, group] of groups.entries()) {
        const card = element('section', '', 'group-board-card');
        const heading = element('div', '', 'group-card-heading');
        heading.append(stageIcon(Boolean(i)),
                       element('h2', (i + 1) + '. ' + group.title));
        card.append(heading, element('p', i ? 'Принятие решения о наличии угрозы' :
          'Выбор контекста, без самостоятельного обнаружения', 'muted'));
        const list = element('div', '', 'group-rule-list');
        for (const id of group.rules) {
          const rule = rules.find(r => r.id === id);
          if (!rule) continue;
          const item = element('article', '', 'group-rule-card');
          const title = element('div', '', 'group-rule-title');
          const info = element('div');
          info.append(element('strong', rule.title), element('small', kinds[rule.kind] || rule.kind, 'group-rule-kind'));
          title.append(handle('rule', rule, 'Перетащить правило «' + rule.title + '»', item), info);
          item.append(title);
          if (!rule.enabled) item.append(element('small', 'Выключено'));
          const up = button('↑', () => {
            const index = group.rules.indexOf(rule.id);
            if (index > 0) place(rule, group, rules.find(r => r.id === group.rules[index - 1]));
          });
          up.title = 'Переместить выше'; up.setAttribute('aria-label', 'Переместить выше: ' + rule.title);
          up.disabled = group.rules[0] === rule.id;
          const down = button('↓', () => {
            const index = group.rules.indexOf(rule.id);
            if (index < group.rules.length - 1) place(rule, group, rules.find(r => r.id === group.rules[index + 2]));
          });
          down.title = 'Переместить ниже'; down.setAttribute('aria-label', 'Переместить ниже: ' + rule.title);
          down.disabled = group.rules[group.rules.length - 1] === rule.id;
          item.append(up, down);
          if (focusId === rule.id) focusNode = up.disabled ? down : up;
          target(item, 'rule', r => r.id !== rule.id && accepts(group, r), r => place(r, group, rule));
          list.append(item);
        }
        card.append(list);
        const drop = element('div', i ? 'ML / Horizon / LLM' : 'Keywords / Regex', 'group-rule-drop');
        target(drop, 'rule', r => accepts(group, r), r => place(r, group));
        card.append(drop);
        if (!i) card.append(element('p', 'Без совпадений анализ продолжается. Большой текст проверяется фрагментами.', 'muted'));
        else {
          const settings = element('div', '', 'group-card-settings');
          select(settings, 'Логика обнаружения', [['any', 'OR — любая модель'],
            ['priority', 'Приоритетная (LLM при наличии)']], neural.mode, value => {
              neural.mode = value; renderThreat();
            });
          if (neural.mode === 'priority') {
            neural.llm = true; neural.strong_action = 'review'; neural.llm_model = '';
            const members = active();
            if (!members.some(r => r.id === neural.leader)) neural.leader = '';
            if (!members.some(r => r.id === neural.supporter) || neural.leader === neural.supporter) neural.supporter = '';
            const choices = other => [['', 'Выберите детектор'], ...members.filter(r => r.id !== other)
              .map(r => [r.id, r.title])];
            const refreshChoices = () => {
              for (const [node, key, other] of [[leader, 'leader', 'supporter'], [supporter, 'supporter', 'leader']]) {
                node.replaceChildren(...choices(neural[other]).map(([value, title]) =>
                  new Option(title, value, false, value === neural[key])));
              }
              validate();
            };
            const leader = select(settings, 'Ведущий детектор', choices(neural.supporter), neural.leader,
              v => { neural.leader = v; refreshChoices(); });
            const supporter = select(settings, 'Подтверждающий детектор', choices(neural.leader), neural.supporter,
              v => { neural.supporter = v; refreshChoices(); });
            input(settings, 'Нижний порог', neural, 'lower', 'number', .55);
            input(settings, 'Порог высокого приоритета арбитража', neural, 'upper', 'number', .85);
            input(settings, 'Порог подтверждения', neural, 'support_threshold', 'number', .55);
            settings.append(element('h3', 'Арбитраж LLM (необязательно)'));
            settings.append(element('p', models.length ? 'Модель из настроек системы: ' + models[0] :
              'LLM не подключена. Приоритетный режим работает без неё; арбитраж пропускается.', 'muted'));
            input(settings, 'Критерий оценки', neural, 'llm_criterion', 'textarea',
              'Определить наличие угрозы взрыва или минирования с учётом контекста.').maxLength = 2000;
            input(settings, 'Порог решения LLM', neural, 'llm_threshold', 'number', .75);
            settings.append(element('p', 'LLM используется автоматически при наличии разрешённого подключения. При расхождении детекторов без LLM — ручная проверка.', 'muted'));
          }
          settings.addEventListener('input', validate);
          card.append(settings);
        }
        grid.append(card);
      }
      const unsupported = rules.filter(r => !groups.some(g => g.rules.includes(r.id)));
      if (unsupported.length) root.append(element('p', 'Неподдерживаемые правила: ' +
        unsupported.map(r => r.title).join(', '), 'muted'));
      validate();
      if (focusNode) focusNode.focus();
    }
    form.addEventListener('submit', event => {
      if (!validate()) { event.preventDefault(); return; }
      form.elements.groups.value = JSON.stringify(groups);
    });
    renderThreat();
    form.dataset.groupsReady = 'true';
    return;
  }
  const add = form.querySelector('[data-add-group]');
  add.addEventListener('click', () => {
    const group = {title: 'Новая группа', mode: 'any', rules: []};
    groups.push(group);
    status.textContent = 'Добавлена новая группа.';
    render({group, open: true});
  });
  form.addEventListener('submit', event => {
    if (mergePanel.hidden === false) {
      event.preventDefault();
      mergePanel.querySelector('select').focus();
      return;
    }
    form.elements.groups.value = JSON.stringify(groups);
  });
  render();
  serialize();
  submitters.forEach(node => { node.disabled = false; });
  form.dataset.groupsReady = 'true';
  }
  document.addEventListener('DOMContentLoaded', initializeRuleGroups);
  document.addEventListener('htmx:afterSettle', initializeRuleGroups);
})();
