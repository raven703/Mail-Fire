(() => {
  const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
  const query = (root, name) => root.querySelector('[data-normalizer-' + name + ']');
  async function json(response) {
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Ошибка проверки');
    return data;
  }
  function showDiff(node, original, result) {
    // All content is assigned through textContent; mail text is never markup.
    node.replaceChildren();
    let a = 0, b = 0;
    while (a < original.length && a < result.length && original[a] === result[a]) a++;
    while (b < original.length-a && b < result.length-a &&
           original[original.length-b-1] === result[result.length-b-1]) b++;
    node.append(document.createTextNode(result.slice(0,a)));
    const mark = document.createElement('mark');
    mark.textContent = result.slice(a, result.length-b);
    if (mark.textContent) node.append(mark);
    node.append(document.createTextNode(result.slice(result.length-b)));
  }
  function render(root, data) {
    const norm = data.normalization || {};
    const rut5 = norm.rut5;
    query(root, 'prepared').textContent = data.prepared;
    showDiff(query(root, 'deterministic'), data.prepared, data.deterministic);
    query(root, 'rut5-section').hidden = !rut5;
    if (rut5) {
      showDiff(query(root, 'rut5'), data.deterministic, data.rut5_text);
      const candidates = query(root, 'candidates');
      candidates.replaceChildren();
      for (const candidate of rut5.candidates || []) {
        const p = document.createElement('p');
        p.textContent = (candidate.accepted ? 'Принято: ' : 'Отклонено: ') + candidate.candidate;
        candidates.append(p);
      }
    }
    query(root, 'output').textContent = data.model_input;
    const changes = {unicode_nfkc:'Unicode', invisible_characters:'невидимые символы',
      mixed_script_or_digits:'подмена букв и цифр', separated_letters:'разделённые буквы'};
    query(root, 'metrics').textContent = 'Преобразования: ' +
      ((norm.transforms || []).map(x => changes[x] || x).join(', ') || 'нет') +
      ' · Детерминированный этап: ' + (norm.deterministic_ms ?? '—') + ' мс' +
      (rut5 ? ' · RuT5: ' + (rut5.duration_ms ?? '—') + ' мс · Принято: ' +
        (rut5.accepted ?? 0) + ' · Отклонено: ' + (rut5.rejected ?? 0) : '');
    query(root, 'results').hidden = false;
    query(root, 'status').textContent = rut5?.error ?
      'RuT5 недоступна (' + rut5.error + '). Показан детерминированный результат.' : 'Проверка завершена.';
  }
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-normalizer-check], [data-normalizer-copy]');
    if (!button) return;
    const root = button.closest('[data-normalizer-preview]');
    if (!root) return;
    const status = query(root, 'status');
    if (button.hasAttribute('data-normalizer-copy')) {
      try { await navigator.clipboard.writeText(query(root, 'output').textContent); status.textContent = 'Скопировано.'; }
      catch { status.textContent = 'Выделите результат и скопируйте вручную.'; }
      return;
    }
    const form = root.closest('form');
    const text = query(root, 'text').value;
    if (!text.trim()) { status.textContent = 'Введите текст.'; return; }
    button.disabled = true;
    query(root, 'results').hidden = true;
    status.textContent = 'Проверка в очереди Neural…';
    try {
      const fields = new FormData(form);
      fields.set('action', 'normalizer_preview');
      fields.set('preview_text', text);
      const url = new URL(form.action, location.href);
      url.search = '';
      const queued = await json(await fetch(url, {method:'POST', body:fields, credentials:'same-origin', cache:'no-store'}));
      if (queued.status === 'DONE') { render(root, queued.result); return; }
      url.searchParams.set('preview_job', queued.id);
      // Stop polling on closing/replacing the editor. Job results expire server-side.
      for (let i=0; i<300 && root.isConnected; i++) {
        const data = await json(await fetch(url, {credentials:'same-origin', cache:'no-store'}));
        if (data.status === 'DONE') { render(root, data.result); return; }
        if (['DEAD','CANCELLED'].includes(data.status)) throw new Error(data.error || 'Проверка остановлена');
        status.textContent = data.status === 'RUNNING' ? 'Нормализация выполняется…' : 'Проверка в очереди Neural…';
        await wait(1000);
      }
      if (root.isConnected) status.textContent = 'Проверка ещё не завершена. Повторите после её окончания.';
    } catch (error) { if (root.isConnected) status.textContent = error.message || 'Ошибка проверки'; }
    finally { if (root.isConnected) button.disabled = false; }
  });
})();