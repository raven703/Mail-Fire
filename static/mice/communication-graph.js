(() => {
  // A peer including its caption fits inside a 132 × 100 rectangle.
  // Chords and gaps between rings exceed the rectangle's diagonal.
  function positions(count) {
    const points = [{x: 0, y: 0}];
    for (const [capacity, radius] of [[10, 280], [16, 460], [24, 700]]) {
      const n = Math.min(count, capacity);
      for (let i = 0; i < n; i++) {
        const angle = 2 * Math.PI * i / n - Math.PI / 2;
        points.push({x: radius * Math.cos(angle), y: radius * Math.sin(angle)});
      }
      count -= n;
    }
    return points;
  }

  const dragged = (x, y) => Math.hypot(x, y) >= 5;
  function free(points, index, x, y) {
    return points.every((p, i) => i === index || Math.abs(x - p.x) >= (i && index ? 140 : 178)
      || Math.abs(y - p.y) >= (i && index ? 108 : 168));
  }
  // Keep arrowheads clear of both circles, including after dragging.
  function edgeEndpoints(center, peer) {
    const dx = peer.x - center.x, dy = peer.y - center.y;
    const length = Math.hypot(dx, dy);
    if (length <= 132) return {x1: center.x, y1: center.y, x2: center.x, y2: center.y};
    return {x1: center.x + 94 * dx / length, y1: center.y + 94 * dy / length,
      x2: peer.x - 35 * dx / length, y2: peer.y - 35 * dy / length};
  }
  function edgeMarkers(peer, id) {
    return {...(peer.incoming > 0 ? {'marker-start': 'url(#' + id + ')'} : {}),
      ...(peer.outgoing > 0 ? {'marker-end': 'url(#' + id + ')'} : {})};
  }
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {positions, dragged, free, edgeEndpoints, edgeMarkers};
    return;
  }

  function svgNode(parent, tag, attrs, value) {
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, val] of Object.entries(attrs)) node.setAttribute(key, val);
    if (value !== undefined) node.textContent = value;
    parent.append(node);
    return node;
  }

  function html(parent, tag, text, href) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (href) node.href = href;
    parent.append(node);
    return node;
  }

  function caption(parent, label, center, action) {
    const width = center ? 156 : 128;
    const line = svgNode(parent, 'text', {y: center ? -5 : 47, 'text-anchor': 'middle',
      class: center ? 'catalog-graph-center-label' : '', ...action});
    const words = label.trim().split(/\s+/);
    for (let i = 0; i < 2 && words.length; i++) {
      const part = svgNode(line, 'tspan', {x: 0, dy: i ? 18 : 0});
      let text = '';
      while (words.length) {
        part.textContent = text ? text + ' ' + words[0] : words[0];
        if (part.getComputedTextLength() > width) break;
        text = part.textContent;
        words.shift();
      }
      if (!text || (i && words.length)) {
        const chars = Array.from(text || words[0]);
        do { part.textContent = chars.join('') + '…'; chars.pop(); }
        while (chars.length && part.getComputedTextLength() > width);
        break;
      }
      part.textContent = text;
    }
  }

  let markerSequence = 0;
  function setup(root) {
    const find = selector => root.querySelector(selector);
    const svg = find('svg'), list = find('[data-peer-list]'), panel = find('[data-connection]');
    const dialog = root.closest('dialog'), form = dialog.querySelector('[data-card-period]');
    const limit = find('[data-limit]'), feedback = dialog.querySelector('[data-feedback]');
    const graph = root.closest('[role=tabpanel]');
    const key = peer => peer.identity_id || peer.email;
    let selected, drawn = [], dirty = true, saved = new Map(), frame;
    const back = find('[data-back]'), more = find('[data-more]');
    const history = [];
    let data = JSON.parse(find('[data-network-json]').textContent);
    let center = {email: ''}, offset, points, nodes, lines, view, gesture, controller;
    const title = peer => peer.label + ' · ' + peer.aliases.join(', ') + ' · писем ' + peer.count + ' · входящие ' + peer.incoming + ' · исходящие ' + peer.outgoing;

    async function request(values, apply, query = root.dataset.query) {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      feedback.textContent = 'Загрузка…';
      const params = new URLSearchParams(query);
      for (const [key, value] of Object.entries({network: 1, focus: center.email, ...values})) params.set(key, value);
      try {
        const response = await fetch(location.pathname + '?' + params, {signal: current.signal, cache: 'no-store'});
        if (!response.ok) throw Error();
        const result = await response.json();
        if (root.isConnected && current === controller) {
          feedback.textContent = '';
          apply(result);
        }
      } catch (error) {
        if (current === controller && error.name !== 'AbortError') feedback.textContent = 'Не удалось загрузить связи. Повторите запрос.';
      } finally {
        if (current === controller) root.inert = false;
      }
    }

    function load(next, direction = 0) {
      request({focus: next.email, limit: limit.value}, result => {
        if (direction > 0) history.push(center);
        if (direction < 0) history.pop();
        center = next;
        data = result;
        render(false);
      });
    }

    function highlight() {
      list.querySelectorAll('[role=option]').forEach(row =>
        row.setAttribute('aria-selected', String(row.dataset.key === selected)));
      nodes?.forEach((node, i) => node.classList.toggle('chosen', !!i && drawn[i - 1] === selected));
    }

    function details(peer, preserve = false) {
      selected = key(peer);
      highlight();
      request({other: peer.email}, result => {
        panel.replaceChildren();
        panel.hidden = false;
        html(panel, 'strong', peer.label);

        html(panel, 'small', peer.aliases.join(', '));
        const counts = html(panel, 'div', '');
        counts.className = 'connection-counts';
        html(counts, 'a', 'Входящие · ' + result.incoming, result.messages_url + '&contact_side=in');
        html(counts, 'a', 'Исходящие · ' + result.outgoing, result.messages_url + '&contact_side=out');
        html(counts, 'a', 'Инциденты · ' + result.incidents, result.incidents_url);
        const actions = html(panel, 'div', '');
        actions.className = 'detail-toolbar';
        html(actions, 'a', 'Открыть переписку', result.messages_url).className = 'action-button';
        if (peer.card) html(actions, 'a', 'Карточка корреспондента', peer.card).className = 'action-button';
        const show = html(actions, 'button', 'Показать его связи');
        show.type = 'button';
        show.addEventListener('click', () => load({email: peer.email, card: peer.card}, 1));
        if (!preserve) panel.parentElement.scrollTop = 0;
      });
    }

    function appendPeers(page) {
      for (const peer of page.top) {
        const row = html(list, 'div', '');
        row.className = 'catalog-peer';
        row.setAttribute('role', 'option');
        row.setAttribute('aria-selected', String(key(peer) === selected));
        row.dataset.key = key(peer);
        row.tabIndex = 0;
        row.setAttribute("aria-label", title(peer));
        const icon = svgNode(row, 'svg', {viewBox: '0 0 24 24', 'aria-hidden': 'true', fill: 'none',
          stroke: 'currentColor', 'stroke-width': 1.7, 'stroke-linecap': 'round'});
        if (peer.identity_id) {
          svgNode(icon, 'circle', {cx:12, cy:7, r:4});
          svgNode(icon, 'path', {d:'M4 21v-2a8 6 0 0 1 16 0v2'});
        } else {
          svgNode(icon, 'rect', {x:2, y:5, width:20, height:14, rx:3});
          svgNode(icon, 'path', {d:'M3 7l9 6 9-6'});
        }
        html(row, 'span', peer.label);
        html(row, 'b', peer.count);
        row.addEventListener('click', () => {
          if (!data.top.some(item => key(item) === key(peer))) {
            data.top[data.top.length - 1] = peer;
            scheduleDraw(true);
          }
          details(peer);
        });
        row.addEventListener('keydown', event => {
          if (['Enter', ' '].includes(event.key)) { event.preventDefault(); row.click(); }
          if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            (event.key === 'ArrowDown' ? row.nextElementSibling : row.previousElementSibling)?.focus();
          }
        });
      }
      offset += page.top.length;
      more.hidden = !page.more;
    }

    function scheduleDraw(preserve) {
      if (!dirty && preserve && points) {
        saved = new Map(drawn.map((id, i) => [id, points[i + 1]]));
      }
      if (!preserve) { saved.clear(); view = null; }
      dirty = true;
      queueDraw();
    }

    function queueDraw() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (!dirty || !svg.isConnected || !svg.clientWidth || !svg.clientHeight) return;
        draw();
        dirty = false;
      });
    }

    function restore() {
      const slots = positions(data.top.length);
      const next = [points[0], ...drawn.map(id => saved.get(id))];
      for (let i = 1; i < next.length; i++) {
        if (next[i]) continue;
        const available = next.filter(Boolean);
        let point = slots.slice(1).find(p => free(available, available.length, p.x, p.y));
        if (!point) {
          point = {...slots[i]};
          while (!free(available, available.length, point.x, point.y)) point.y += 180;
        }
        next[i] = point;
      }
      points = next;
      place();
    }

    function place() {
      points.forEach(({x, y}, i) => {
        nodes[i].setAttribute('transform', 'translate(' + x + ' ' + y + ')');
        if (i) {
          const line = lines[i - 1];
          for (const [key, val] of Object.entries(edgeEndpoints(points[0], {x, y})))
            line.setAttribute(key, val);
        }
      });
    }

    function viewport() {
      svg.setAttribute('viewBox', [view.x, view.y, view.size, view.size].join(' '));
    }
    function reset() {
      points = positions(data.top.length);
      const half = Math.max(175, ...points.map(p => Math.hypot(p.x, p.y) + 82));
      view = {x: -half, y: -half, size: 2 * half};
      place();
      viewport();
    }
    function zoom(factor, x = view.x + view.size / 2, y = view.y + view.size / 2) {
      const size = Math.min(4200, Math.max(150, view.size / factor));
      view.x = x + (view.x - x) * size / view.size;
      view.y = y + (view.y - y) * size / view.size;
      view.size = size;
      viewport();
    }

    function render(preserve = false) {
      back.disabled = !history.length;
      find('[data-center]').textContent = data.label;
      find('[data-empty]').hidden = data.top.length > 0;
      const scroll = preserve ? list.scrollTop : 0;
      const match = preserve && data.top.find(peer => key(peer) === selected);
      if (!match) { panel.hidden = true; selected = null; }
      list.replaceChildren();
      offset = 0;
      appendPeers(data);
      list.scrollTop = scroll;
      scheduleDraw(preserve);
      if (match) details(match, true);
    }

    function draw() {
      drawn = data.top.map(key);
      svg.replaceChildren();
      const defs = svgNode(svg, 'defs', {});
      // Each dialog needs its own SVG marker ID.
      const id = svg.dataset.arrowId || (svg.dataset.arrowId = 'communication-arrow-' + (++markerSequence));
      const marker = svgNode(defs, 'marker', {id, viewBox: '0 0 12 12', refX: 11, refY: 6,
        markerWidth: 20, markerHeight: 20, markerUnits: 'userSpaceOnUse', orient: 'auto-start-reverse'});
      svgNode(marker, 'path', {d: 'M 0 0 L 12 6 L 0 12 Z', fill: 'currentColor'});
      lines = data.top.map(peer => {
        const line = svgNode(svg, 'line', {stroke: 'currentColor', opacity: .65,
          'stroke-width': 1 + 5 * peer.width / 100,
          ...edgeMarkers(peer, id)});
        svgNode(line, 'title', {}, 'Входящие: ' + peer.incoming + ' · Исходящие: ' + peer.outgoing);
        return line;
      });
      nodes = [null, ...data.top].map((peer, i) => {
        const group = svgNode(svg, 'g', {'data-index': i});
        const label = peer ? title(peer) : data.label + ' · ' + data.emails.join(', ');
        group.setAttribute("aria-label", label);
        if (!peer) {
          svgNode(group, 'circle', {r: 88, class: 'catalog-graph-center'});
          caption(group, data.label, true, center.card ?
            {role: 'link', tabindex: 0, 'data-action': 'center', 'aria-label': label} : {});
        } else {
          const button = {role: 'button', tabindex: 0, 'data-action': 'details', 'aria-label': label};
          const link = {role: 'link', tabindex: 0, 'aria-label': 'Переписка · ' + label, 'data-action': 'mail'};
          svgNode(group, 'circle', {r: 29, class: 'catalog-graph-peer' +
            (peer.kind === 'external' ? ' external' : ''), ...button});
          svgNode(group, 'text', {y: 5, 'text-anchor': 'middle', ...link}, peer.count);
          caption(group, peer.label, false, peer.card ?
            {...link, 'data-action': 'card', 'aria-label': 'Карточка · ' + peer.label} : button);
        }
        return group;
      });
      if (view) restore(); else reset();
      highlight();
    }

    function activate(target) {
      const action = target.closest('[data-action]')?.dataset.action;
      if (!action) return;
      if (action === 'center') return window.location.assign(center.card);
      const peer = data.top[Number(target.closest('g').dataset.index) - 1];
      if (action === 'details') details(peer);
      else window.location.assign(action === 'mail' ? peer.messages_url : peer.card);
    }
    svg.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        activate(event.target);
      }
    });
    svg.addEventListener('pointerdown', event => {
      if (event.button !== 0 || gesture) return;
      event.preventDefault();
      const i = Number(event.target.closest('g')?.dataset.index);
      gesture = {id: event.pointerId, target: event.target, i, start: points[i] || {...view},
        x: event.clientX, y: event.clientY, unit: 1 / svg.getScreenCTM().a};
      svg.setPointerCapture(event.pointerId);
    });
    svg.addEventListener('pointermove', event => {
      if (gesture?.id !== event.pointerId) return;
      const g = gesture, dx = event.clientX - g.x, dy = event.clientY - g.y;
      if (!g.moved && !dragged(dx, dy)) return;
      g.moved = true;
      if (Number.isNaN(g.i)) {
        view.x = g.start.x - dx * g.unit;
        view.y = g.start.y - dy * g.unit;
        viewport();
      } else {
        const x = g.start.x + dx * g.unit, y = g.start.y + dy * g.unit;
        if (free(points, g.i, x, y)) {
          points[g.i] = {x, y};
          place();
        }
      }
    });
    svg.addEventListener('pointerup', event => {
      if (gesture?.id !== event.pointerId) return;
      const g = gesture;
      gesture = null;
      if (!g.moved && !dragged(event.clientX - g.x, event.clientY - g.y)) activate(g.target);
    });
    svg.addEventListener('lostpointercapture', () => { gesture = null; });
    svg.addEventListener('wheel', event => {
      if (!event.ctrlKey || !view) return;
      event.preventDefault();
      const p = new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
      zoom(event.deltaY < 0 ? 1.15 : 1 / 1.15, p.x, p.y);
    }, {passive: false});
    root.querySelectorAll('[data-zoom]').forEach(button =>
      button.addEventListener('click', () => zoom(Number(button.dataset.zoom))));
    find('[data-reset]').addEventListener('click', reset);
    limit.addEventListener('change', () => load(center));
    back.addEventListener('click', () => load(history.at(-1), -1));
    more.addEventListener('click', () => request({limit: 50, offset}, appendPeers));
    function rememberTab() {
      const url = new URL(location.href);
      if (graph.hidden) url.searchParams.delete('card_tab');
      else url.searchParams.set('card_tab', 'graph');
      window.history.replaceState(window.history.state, '', url);
      queueDraw();
    }
    graph.addEventListener('mice:tab', rememberTab);
    const period = form.elements.days;
    const apply = form.querySelector('[data-apply]');
    function custom() {
      apply.hidden = period.value !== 'custom';
      form.elements.start.required = form.elements.end.required = !apply.hidden;
    }
    custom();
    period.addEventListener('change', () => {
      custom();
      if (apply.hidden) form.requestSubmit();
      else {
        controller?.abort();
        root.inert = false;
        feedback.textContent = '';
      }
    });
    form.addEventListener('submit', event => {
      event.preventDefault();
      const url = new URL(location.href);
      for (const name of ['range', 'days', 'start', 'end', 'start_offset', 'end_offset']) url.searchParams.delete(name);
      for (const [name, value] of new FormData(form)) {
        if (name === 'days' && value === 'custom') url.searchParams.set('range', 'custom');
        else url.searchParams.set(name, value);
      }
      root.inert = true;
      request({card_data: 1, limit: limit.value}, result => {
        root.dataset.query = result.query;
        dialog.querySelector('[data-activity]').innerHTML = result.activity;
        const links = dialog.querySelectorAll('.catalog-overview a[href^="/employees/"], .catalog-aliases a');
        for (const a of links) a.search = result.query;
        if (center.card) center.card = new URL(center.card, location.href).pathname + '?' + result.query;
        for (const entry of history) if (entry.card) entry.card = new URL(entry.card, location.href).pathname + '?' + result.query;
        const edit = dialog.querySelector('.catalog-footer a');
        if (edit) edit.search = url.search + '&edit=1';
        const close = new URL(dialog.dataset.closeUrl, location.href);
        close.search = url.search;
        close.searchParams.delete('card_tab');
        dialog.dataset.closeUrl = close.pathname + close.search;
        window.history.replaceState(window.history.state, '', url);
        data = result;
        render(true);
      }, url.search);
    });
    dialog.addEventListener('close', () => { controller?.abort(); cancelAnimationFrame(frame); });
    render();
  }

  const seen = new WeakSet();
  function initialize() {
    document.querySelectorAll('[data-network]').forEach(root => {
      if (!seen.has(root)) {
        seen.add(root);
        setup(root);
      }
    });
  }
  document.addEventListener('DOMContentLoaded', initialize);
  document.addEventListener('htmx:afterSettle', initialize);
  document.addEventListener('htmx:historyRestore', initialize);
  window.addEventListener('pageshow', initialize);
})();
