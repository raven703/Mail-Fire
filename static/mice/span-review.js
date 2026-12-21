(() => {
  function editor(form) {
    const data = JSON.parse(document.getElementById('span-data').textContent);
    const source = form.querySelector('[data-source]');
    const feedback = form.querySelector('[data-feedback]');
    const coverage = form.elements.coverage;
    coverage.value = data.span_annotation_status;
    const chars = Array.from(data.text);
    const spans = data.threat_spans;
    function draw() {
      let index = 0;
      source.replaceChildren();
      for (const span of spans) {
        source.append(chars.slice(index, span.start).join(''));
        const mark = document.createElement('mark');
        mark.textContent = chars.slice(span.start, span.end).join('');
        mark.title = 'Убрать выделение';
        mark.tabIndex = 0;
        mark.setAttribute('role', 'button');
        const remove = () => {
          spans.splice(spans.indexOf(span), 1);
          if (!spans.length) coverage.value = 'unannotated';
          draw();
        };
        mark.onclick = remove;
        mark.onkeydown = e => {
          if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); remove(); }
        };
        source.append(mark);
        index = span.end;
      }
      source.append(chars.slice(index).join(''));
      feedback.textContent = 'Фрагментов — ' + spans.length;
    }
    const add = form.querySelector('[data-add]');
    if (add) {
      add.onmousedown = e => e.preventDefault();
      add.onclick = () => {
        const selection = window.getSelection();
        if (!selection.rangeCount || selection.isCollapsed ||
            !source.contains(selection.getRangeAt(0).commonAncestorContainer)) {
          feedback.textContent = 'Выделите фразу в тексте письма.';
          return;
        }
        const range = selection.getRangeAt(0);
        const before = document.createRange();
        before.selectNodeContents(source);
        before.setEnd(range.startContainer, range.startOffset);
        const start = Array.from(before.toString()).length;
        const end = start + Array.from(range.toString()).length;
        if (!range.toString().trim() || spans.some(s => s.start < end && start < s.end)) {
          feedback.textContent = 'Выберите непустой фрагмент без пересечений.';
          return;
        }
        spans.push({start, end});
        spans.sort((a,b) => a.start-b.start);
        if (coverage.value === 'unannotated') coverage.value = 'partial';
        draw();
      };
    }
    form.querySelector('[data-clear]').onclick = () => {
      spans.length = 0;
      coverage.value = 'unannotated';
      draw();
    };
    form.onsubmit = e => {
      if ((coverage.value === 'unannotated' && spans.length) ||
          (coverage.value !== 'unannotated' && data.positive && !spans.length)) {
        e.preventDefault();
        feedback.textContent = 'Проверьте степень разметки и выделенные фрагменты.';
        return;
      }
      const {id, category, revision} = data;
      form.elements.annotation.value = JSON.stringify({id, category, revision,
        span_annotation_status: coverage.value, threat_spans: spans});
    };
    draw();
  }
  function init() {
    document.querySelectorAll('[data-span-review],[data-span-export],[data-training-options]').forEach(form => {
      if (form.dataset.spanReady) return;
      form.dataset.spanReady = '1';
      if (form.hasAttribute('data-span-review')) return editor(form);
      if (form.hasAttribute('data-span-export')) {
        form.addEventListener('formdata', e => {
          document.querySelectorAll('[name="example_ids"]:checked').forEach(box =>
            e.formData.append('example_ids', box.value));
        });
        return;
      }
      const selector = form.elements.parent_model || form.elements.engine;
      const panel = form.querySelector('[data-head-mode]');
      if (!selector || !panel) return;
      function update() {
        const selected = selector.selectedOptions[0];
        const multi = selector.name === 'engine' ? selector.value === 'rubert-multitask' :
          selected && selected.dataset.engine === 'rubert-multitask';
        panel.hidden = form.elements.head_mode.disabled = !multi;
        if (!form.elements.parent_model) form.elements.head_mode.querySelector('[value="classification"]').disabled = true;
      }
      selector.addEventListener('change', update);
      update();
    });
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
