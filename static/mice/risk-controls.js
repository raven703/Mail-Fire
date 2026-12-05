/* Native risk controls: draft-only, keyboard accessible, HTMX/formset safe. */
(() => {
  const parse = id => {
    const node = document.getElementById(id);
    try { return node ? JSON.parse(node.textContent) : null; } catch { return null; }
  };
  const number = value => Math.max(0, Math.min(100, Math.round(Number(value) || 0)));
  function refresh(root = document) {
    root.querySelectorAll('[data-risk-control]').forEach(control => {
      const range = control.querySelector('[data-risk-range]');
      const value = number(range.value);
      control.querySelector('[data-risk-value]').textContent = value + ' / 100';
      control.querySelector('[data-risk-number]').value = value;
      control.dataset.severity = value >= 70 ? 'HIGH' : value >= 40 ? 'MEDIUM' : 'LOW';
      control.querySelector('[data-risk-severity]').textContent = 'Критичность: ' + (value >= 70 ? 'Высокая' : value >= 40 ? 'Средняя' : 'Низкая');
    });
    document.querySelectorAll('[data-structured-rule]').forEach(editor => {
      const inherit = editor.querySelector('[data-inherit-risk]');
      if (!inherit || inherit.type === 'hidden') return;
      const form = editor.closest('form');
      const base = form?.querySelector('[data-category-risk] [data-risk-range]');
      const value = number(base ? base.value : editor.dataset.baseRisk);
      editor.dataset.effectiveRisk = inherit.checked ? value : number(editor.querySelector('[data-risk-range]').value);
      editor.querySelector('[data-inherited-risk]').textContent = 'Наследуемый риск: ' + value + ' / 100 · Категория';
      editor.querySelector('[data-inherited-risk]').hidden = !inherit.checked;
      editor.querySelector('[data-individual-risk]').hidden = inherit.checked;
      editor.querySelector('[data-risk-number]').disabled = inherit.checked;
    });
    document.querySelectorAll('[data-policy-risk-threshold]').forEach(panel => {
      panel.hidden = panel.closest('form').querySelector('[name="risk_mode"]:checked')?.value !== 'minimum';
    });
    warnings();
  }
  function warnings() {
    const policyData = parse('risk-policy-data');
    const categoryData = parse('risk-category-data');
    document.querySelectorAll('[data-risk-warnings]').forEach(panel => {
      const form = panel.closest('form');
      const data = form?.querySelector('[name="risk_mode"]') ? policyData : categoryData;
      if (!data || !form) return;
      const snapshot = structuredClone(data.snapshot);
      if (data.category_id && snapshot.categories[data.category_id]) {
        const base = form.querySelector('[data-category-risk] [data-risk-range]');
        if (base) snapshot.categories[data.category_id].base_risk = number(base.value);
        const override = form.querySelector('[name="override_builtin_risk"]');
        if (override) snapshot.categories[data.category_id].override_builtin_risk = override.checked;
        form.querySelectorAll('[data-structured-rule]').forEach(editor => {
          const id = editor.querySelector('[name$="-id"]')?.value || Object.keys(snapshot.rules).find(id => id === form.action.split('/').filter(Boolean).pop()) || editor.querySelector('[name$="title"]')?.name;
          const inherit = editor.querySelector('[data-inherit-risk]');
          const risk = editor.querySelector('[data-risk-range]');
          if (!inherit || !risk) return;
          const enabled = editor.querySelector('[name$="enabled"]');
          const deleted = editor.querySelector('[name$="-DELETE"]');
          snapshot.rules[id] = {category_id: data.category_id, risk: number(risk.value), inherit_risk: inherit.checked,
            active: Boolean(enabled?.checked && !deleted?.checked), context: false};
        });
        if (form.querySelector('[name$="inherit_all"]:checked')) {
          Object.values(snapshot.rules).filter(r => r.category_id === data.category_id && !r.context).forEach(r => r.inherit_risk = true);
        }
      }
      let policies = data.policies || [];
      if (policyData === data) {
        const selected = [...form.querySelectorAll('[name="categories"]:checked, select[name="categories"] option:checked')].map(e => e.value);
        policies = [{name: '', conditions: {categories: selected,
          risk_filter_enabled: form.querySelector('[name="risk_mode"]:checked')?.value === 'minimum',
          min_risk: number(form.querySelector('[name="min_risk"]')?.value)}}];
      }
      const messages = [];
      policies.forEach(policy => {
        const c = policy.conditions;
        if (c.risk_filter_enabled === false) return;
        const selected = c.categories?.length ? c.categories : Object.keys(snapshot.categories);
        selected.forEach(cid => {
          if (data.category_id && cid !== data.category_id) return;
          const cat = snapshot.categories[cid];
          if (!cat || !cat.active || (cat.mode === 'builtin' && !cat.override_builtin_risk)) return;
          const rules = Object.values(snapshot.rules).filter(r => r.category_id === cid && r.active && !r.context);
          const risks = cat.mode === 'builtin' || (cat.mode === 'ml' && !rules.length) ? [cat.base_risk] : rules.map(r => r.inherit_risk ? cat.base_risk : r.risk);
          const below = [...new Set(risks.filter(r => r < c.min_risk))];
          if (below.length) messages.push((policy.name ? policy.name + ' · ' : '') + cid + ': риск ' + below.join(', ') +
            ' ниже порога ' + c.min_risk + '. Эти находки сами по себе не пройдут фильтр; остальные условия политики также действуют.');
        });
      });
      const list = panel.querySelector('[data-risk-warning-list]');
      list.replaceChildren(...messages.map(text => { const p = document.createElement('p'); p.textContent = text; return p; }));
      panel.hidden = !messages.length;
    });
  }
  const onInput = event => {
    if (event.target.matches('[data-risk-number]')) {
      event.target.closest('[data-risk-control]').querySelector('[data-risk-range]').value = number(event.target.value);
    }
    refresh();
  };
  document.addEventListener('input', onInput, true);
  document.addEventListener('change', onInput, true);
  document.addEventListener('change', event => {
    if (!event.target.matches('[name$="inherit_all"]') || !event.target.checked) return;
    const form = event.target.closest('form');
    const controls = [...form.querySelectorAll('[data-inherit-risk]')].filter(e => e.type !== 'hidden' && !e.closest('[data-deleted]'));
    const count = controls.filter(e => !e.checked).length;
    if (!window.confirm('Перевести правила на риск категории? Индивидуальных настроек будет заменено: ' + count + '. Изменение применяется только при сохранении.')) { event.target.checked = false; return; }
    controls.forEach(e => { e.checked = true; e.dispatchEvent(new Event('change', {bubbles: true})); });
    refresh();
  });
  document.addEventListener('DOMContentLoaded', () => refresh());
  document.addEventListener('htmx:afterSettle', () => refresh());
  document.addEventListener('click', event => {
    if (event.target.closest('[data-add-rule], [data-delete-rule]')) queueMicrotask(() => refresh());
  });
})();