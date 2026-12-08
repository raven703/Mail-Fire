(() => {
  const form = document.getElementById('rule-group-editor');
  if (!form) return;
  const groups = JSON.parse(document.getElementById('initial-rule-groups').textContent);
  const rules = JSON.parse(document.getElementById('available-group-rules').textContent);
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
})();
