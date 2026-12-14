/* Each selected file is its own bounded HTTP request. No dependencies. */
(() => {
  const selector = 'form[data-mail-upload]';
  let running = false;
  window.addEventListener('beforeunload', event => {
    if (running) { event.preventDefault(); event.returnValue = ''; }
  });
  document.addEventListener('htmx:beforeRequest', event => {
    if (running && event.detail.target?.id === 'mice-content') {
      event.preventDefault();
      window.alert('Загрузка ещё идёт. Завершите текущий импорт перед переходом.');
    }
  });
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!form.matches(selector)) return;
    event.preventDefault();
    if (running || form.dataset.completed) return;
    const input = form.querySelector('input[type=file]');
    const files = Array.from(input.files);
    if (!files.length) return;
    const result = form.parentElement.querySelector('[data-upload-results]');
    const rows = result.querySelector('[data-upload-rows]');
    const progress = result.querySelector('[data-upload-progress]');
    const summary = result.querySelector('[data-upload-summary]');
    const button = form.querySelector('button[type=submit]');
    const csrf = form.querySelector('[name=csrfmiddlewaretoken]').value;
    const token = form.querySelector('[name=delivery_id]').value;
    const limit = Number(form.dataset.maxBytes);
    let accepted = 0, rejected = 0, unknown = 0, done = 0;
    rows.replaceChildren();
    result.hidden = false;
    progress.max = files.length;
    progress.value = 0;
    running = true;
    input.disabled = button.disabled = true;
    const update = () => {
      progress.value = done;
      summary.textContent = (done === files.length ? 'Загрузка завершена. ' : 'Загрузка: ') +
        done + ' из ' + files.length + ' · Принято: ' + accepted +
        ' · Отклонено: ' + rejected + ' · Не подтверждено: ' + unknown;
    };
    const request = async (data) => {
      const abort = new AbortController();
      const deadline = window.setTimeout(() => abort.abort(), 300000);
      try {
        const response = await fetch(form.action, {method: 'POST', body: data, credentials: 'same-origin',
          signal: abort.signal, redirect: 'error', headers: {'X-CSRFToken': csrf, 'X-MICE-Upload': 'file', Accept: 'application/json'}});
        let body = {};
        if ((response.headers.get('content-type') || '').includes('application/json')) {
          try { body = await response.json(); } catch (_) { /* A proxy can return invalid JSON. */ }
        }
        return {response, body};
      } finally { window.clearTimeout(deadline); }
    };
    const fields = index => {
      const data = new FormData();
      data.set('delivery_id', token);
      data.set('file_index', String(index));
      return data;
    };
    const report = async (file, index, reason) => {
      const data = fields(index);
      data.set('report', reason);
      data.set('name', file.name);
      data.set('size', String(file.size));
      try {
        const {body} = await request(data);
        return body.status === 'rejected' ? body.error : 'Отказ не сохранён в истории';
      } catch (_) { return 'Отказ не сохранён в истории'; }
    };
    update();
    try {
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        const row = rows.insertRow();
        row.insertCell().textContent = file.name;
        row.insertCell().textContent = file.size.toLocaleString('ru-RU');
        const cell = row.insertCell();
        cell.textContent = 'Загружается…';
        try {
          if (file.size > limit && limit > 0) {
            const recorded = await report(file, i, 'size');
            cell.textContent = 'Отклонено: превышен лимит ' + limit.toLocaleString('ru-RU') + ' байт. ' + recorded;
            rejected++;
          } else {
            const data = fields(i);
            data.set('message', file, file.name);
            const {response, body} = await request(data);
            if (response.status === 413) {
              cell.textContent = 'Отклонено: HTTP 413. ' + await report(file, i, 'proxy_413');
              rejected++;
            } else if (response.status === 202 && body.status === 'accepted') {
              cell.textContent = body.label || 'Принято';
              if (body.url && body.url.startsWith('/') && !body.url.startsWith('//')) {
                const link = document.createElement('a');
                link.href = body.url; link.textContent = ' · Открыть'; cell.append(link);
              }
              accepted++;
            } else if (body.status === 'rejected' || [400, 401, 403, 415].includes(response.status)) {
              cell.textContent = 'Отклонено: ' + (body.error || 'HTTP ' + response.status);
              rejected++;
            } else {
              cell.textContent = 'Приём не подтверждён: HTTP ' + response.status + '. Проверьте историю импорта.';
              unknown++;
            }
          }
        } catch (_) {
          // A lost response might follow a durable commit. Never claim failure
          // or automatically create a new delivery after an ambiguous error.
          cell.textContent = 'Приём не подтверждён: ошибка соединения. Проверьте историю импорта.';
          unknown++;
        }
        done++; update();
      }
    } finally {
      running = false;
      form.dataset.completed = 'true';
      // The delivery token identifies this exact batch; reload for a new one.
      button.disabled = true;
      const again = document.createElement('a');
      again.className = 'action-button'; again.href = form.action; again.textContent = 'Загрузить ещё';
      result.append(again);
    }
  });
})();
