/* Read-only background polling: never replace rows, forms or table. */
(() => {
  const selector = 'table[data-message-status-url]';
  let table = null, timer = null, request = null, generation = 0, failures = 0;
  const setText = (node, value) => {
    if (node && node.textContent !== String(value)) node.textContent = String(value);
  };
  const setClass = (node, value) => {
    if (node && node.className !== value) node.className = value;
  };
  const setHidden = (node, value) => {
    if (node && node.hidden !== value) node.hidden = value;
  };
  function update(row, data) {
    const status = row.querySelector('[data-live-status]');
    setClass(status, 'badge message-processing-badge ' + data.state);
    if (status && status.dataset.statusKind !== data.kind) status.dataset.statusKind = data.kind;
    setText(status?.querySelector('[data-status-label]'), data.label);
    const tooltip = data.state === 'PARTIAL' ? (data.reason || '') : '';
    if (status && status.title !== tooltip) status.title = tooltip;
    const reason = row.querySelector('[data-live-reason]');
    setText(reason, data.state === 'PARTIAL' ? '' : (data.reason || ''));
    setHidden(reason, data.state === 'PARTIAL' || !data.reason);
    const severity = row.querySelector('[data-live-severity]');
    const risk = row.querySelector('[data-live-risk]');
    const hasRisk = data.risk !== null && Boolean(data.severity);
    setClass(severity, 'badge ' + (data.severity || ''));
    setText(severity, data.severity || '');
    setText(risk, hasRisk ? data.risk + '/100' : '');
    setHidden(severity, !hasRisk);
    setHidden(risk, !hasRisk);
    setHidden(row.querySelector('[data-live-no-risk]'), hasRisk);
    setText(row.querySelector('[data-live-attachments]'), data.attachments);
    setText(row.querySelector('[data-live-incidents]'), data.incidents);
  }
  function stop() {
    generation++;
    clearTimeout(timer);
    timer = null;
    request?.abort();
    request = null;
  }
  function schedule(delay) {
    clearTimeout(timer);
    if (table?.isConnected && !document.hidden) timer = setTimeout(poll, delay);
  }
  async function poll() {
    if (!table?.isConnected || document.hidden || request) return;
    const current = table, version = generation;
    const rows = [...current.querySelectorAll('tbody tr[data-message-id]')];
    if (!rows.length) return;
    const url = new URL(current.dataset.messageStatusUrl, window.location.href);
    const controller = new AbortController();
    request = controller;
    const deadline = setTimeout(() => controller.abort(), 10000);
    try {
      // Keep the existing 50-ID server bound for a 100-row page.
      const batches = [];
      for (let offset = 0; offset < rows.length; offset += 50) {
        const part = new URL(url.href);
        rows.slice(offset, offset+50).forEach(row => part.searchParams.append('id', row.dataset.messageId));
        batches.push(part);
      }
      const payload = {rows: {}};
      for (const part of batches) {
        const response = await fetch(part, {
          signal: controller.signal, credentials: 'same-origin', cache: 'no-store',
          headers: {'Accept': 'application/json'}
        });
        if (!response.ok || !response.headers.get('Content-Type')?.includes('application/json')) {
          throw new Error('Status unavailable');
        }
        const data = await response.json();
        if (!data.rows || typeof data.rows !== 'object') throw new Error('Invalid status response');
        Object.assign(payload.rows, data.rows);
      }
      if (version !== generation || current !== table || !current.isConnected || document.hidden || controller.signal.aborted) return;
      if (!payload.rows || typeof payload.rows !== 'object') throw new Error('Invalid status response');
      rows.forEach(row => {
        if (row.isConnected && Object.prototype.hasOwnProperty.call(payload.rows, row.dataset.messageId)) {
          update(row, payload.rows[row.dataset.messageId]);
        }
      });
      failures = 0;
    } catch (error) {
      if (version === generation) failures++;
    } finally {
      clearTimeout(deadline);
      if (request === controller) request = null;
      if (version === generation) schedule(Math.min(30000, 3000 * 2 ** Math.min(failures, 4)));
    }
  }
  function initialize() {
    const next = document.querySelector(selector);
    if (next === table) return;
    stop();
    table = next;
    failures = 0;
    schedule(3000);
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
  document.addEventListener('htmx:beforeCleanupElement', event => {
    if (table && (event.detail.elt === table || event.detail.elt.contains(table))) {
      stop();
      table = null;
    }
  });
  document.addEventListener('visibilitychange', () => {
    stop();
    if (!document.hidden) {
      failures = 0;
      schedule(0);
    }
  });
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', () => { initialize(); if (!request) schedule(0); });
})();
