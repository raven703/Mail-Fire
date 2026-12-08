(() => {
  const form = document.getElementById('rule-group-editor');
  if (!form) return;
  const groups = JSON.parse(document.getElementById('initial-rule-groups').textContent);
  const rules = JSON.parse(document.getElementById('available-group-rules').textContent);
  const root = form.querySelector('[data-groups]');

  function element(tag, text) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
  }

  function field(parent, label, input) {
    const wrapper = element('label', label + ' ');
    wrapper.append(input);
    parent.append(wrapper);
  }

  function select(parent, label, values, current, onChange) {
    const input = element('select');
    for (const [value, title] of values) input.add(new Option(title, value, false, value === current));
    input.addEventListener('change', () => onChange(input.value));
    field(parent, label, input);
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

  function move(id, target) {
    if (!rules.some(rule => rule.id === id)) return;
    for (const group of groups) group.rules = group.rules.filter(value => value !== id);
    if (target !== '') groups[Number(target)].rules.push(id);
    render(id);
  }

  function render(focusRule) {
    root.replaceChildren();
    const destinations = [['', 'Без группы'], ...groups.map((group, index) => [String(index), group.title])];
    function list(parent, assigned, index) {
      const items = element('ul');
      parent.append(items);
      for (const rule of rules.filter(rule => assigned.includes(rule.id))) {
        const item = element('li');
        const label = element('strong', rule.title);
        label.draggable = true;
        label.addEventListener('dragstart', event => {
          event.dataTransfer.setData('text/plain', rule.id);
          event.dataTransfer.effectAllowed = 'move';
        });
        item.append(label);
        if (!rule.enabled) item.append(element('span', ' · Выключено'));
        select(item, 'Переместить правило «' + rule.title + '»', destinations, index, value => move(rule.id, value));
        items.append(item);
        const mover = item.querySelector('select');
        mover.dataset.moveRule = '';
        if (rule.id === focusRule) mover.focus();
      }
    }

    function dropTarget(block, target) {
      block.addEventListener('dragover', event => event.preventDefault());
      block.addEventListener('drop', event => {
        event.preventDefault();
        move(event.dataTransfer.getData('text/plain'), target);
      });
    }

    for (const [index, group] of groups.entries()) {
      const card = element('fieldset');
      card.append(element('legend', group.title));
      root.append(card);
      dropTarget(card, String(index));
      const title = input(card, 'Название группы', group, 'title', 'text', 'Группа');
      title.maxLength = 160;
      title.addEventListener('input', () => {
        card.querySelector('legend').textContent = title.value;
        root.querySelectorAll('select[data-move-rule]').forEach(selectNode => {
          selectNode.options[index + 1].textContent = title.value;
        });
      });
      select(card, 'Логика', [['any', 'Любое правило (OR)'], ['all', 'Все правила (AND)'],
        ['priority', 'Приоритетное обнаружение']], group.mode, value => { group.mode = value; render(); });
      list(card, group.rules, String(index));
      if (group.mode === 'priority') {
        const choices = [['', 'Выберите правило'], ...rules.filter(rule => group.rules.includes(rule.id))
          .map(rule => [rule.id, rule.title])];
        select(card, 'Ведущее правило', choices, group.leader, value => { group.leader = value; });
        select(card, 'Подтверждающее правило', choices, group.supporter, value => { group.supporter = value; });
        input(card, 'Нижний порог ведущего', group, 'lower', 'number', 0.55);
        input(card, 'Порог сильного сигнала ведущего', group, 'upper', 'number', 0.85);
        input(card, 'Порог подтверждения', group, 'support_threshold', 'number', 0.55);
        if (!group.strong_action) group.strong_action = 'review';
        select(card, 'Действие при сильном одиночном сигнале', [
          ['incident', 'Достаточно для инцидента'], ['review', 'Отправить на проверку'],
          ['diagnostic', 'Только записать результат']
        ], group.strong_action, value => { group.strong_action = value; });
        input(card, 'Передать спорный результат настроенной LLM для окончательной оценки', group, 'llm', 'checkbox', false)
          .addEventListener('change', () => render());
        if (group.llm_threshold == null) group.llm_threshold = 0.75;
        if (group.llm) {
          input(card, 'Критерий оценки LLM', group, 'llm_criterion', 'textarea', '').maxLength = 2000;
          input(card, 'Порог решения LLM', group, 'llm_threshold', 'number', 0.75);
        }
      }
      const remove = element('button', 'Удалить группу');
      remove.type = 'button';
      remove.addEventListener('click', () => { groups.splice(index, 1); render(); });
      card.append(remove);
    }

    const pool = element('fieldset');
    pool.append(element('legend', 'Правила без группы'));
    root.append(pool);
    dropTarget(pool, '');
    list(pool, rules.filter(rule => !groups.some(group => group.rules.includes(rule.id))).map(rule => rule.id), '');
  }

  form.querySelector('[data-add-group]').addEventListener('click', () => {
    groups.push({title: 'Новая группа', mode: 'any', rules: []});
    render();
  });
  form.addEventListener('submit', () => {
    form.elements.groups.value = JSON.stringify(groups);
  });
  render();
})();
