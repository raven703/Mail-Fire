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
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {positions, dragged, free};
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
    let rest = Array.from(label);
    for (let i = 0; i < 2 && rest.length; i++) {
      const part = svgNode(line, 'tspan', {x: 0, dy: i ? 18 : 0});
      let used = 0;
      while (used < rest.length) {
        part.textContent = rest.slice(0, used + 1).join('') + (i && used + 1 < rest.length ? '…' : '');
        if (part.getComputedTextLength() > width) break;
        used++;
      }
      part.textContent = rest.splice(0, used).join('') + (i && rest.length ? '…' : '');
    }
  }

  function setup(root) {
    const find = selector => root.querySelector(selector);
    const svg = find('svg'), list = find('[data-peer-list]'), panel = find('[data-connection]');
    const limit = find('[data-limit]'), feedback = find('[data-feedback]');
    const back = find('[data-back]'), more = find('[data-more]');
    const history = [];
    let data = JSON.parse(find('#catalog-network').textContent);
    let center = {email: ''}, offset, points, nodes, lines, view, gesture, controller;
    const title = peer => peer.label + ' · ' + peer.aliases.join(', ') + ' · писем ' + peer.count;

    async function request(values, apply) {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      feedback.textContent = 'Загрузка…';
      const params = new URLSearchParams(root.dataset.query);
      for (const [key, value] of Object.entries({network: 1, focus: center.email, ...values})) params.set(key, value);
      try {
        const response = await fetch('?' + params, {signal: current.signal, cache: 'no-store'});
        if (!response.ok) throw Error();
        const result = await response.json();
        if (root.isConnected && current === controller) {
          feedback.textContent = '';
          apply(result);
        }
      } catch (error) {
        if (error.name !== 'AbortError') feedback.textContent = 'Не удалось загрузить связи. Повторите запрос.';
      }
    }

    function load(next, direction = 0) {
      request({focus: next.email, limit: limit.value}, result => {
        if (direction > 0) history.push(center);
        if (direction < 0) history.pop();
        center = next;
        data = result;
        render();
      });
    }

    function details(peer) {
      request({other: peer.email}, result => {
        panel.replaceChildren();
        panel.hidden = false;
        html(panel, 'strong', data.label + ' ↔ ' + peer.label);
        html(panel, 'p', peer.aliases.join(', '));
        html(panel, 'a', 'Входящие · ' + result.incoming, result.messages_url + '&contact_side=in');
        html(panel, 'a', 'Исходящие · ' + result.outgoing, result.messages_url + '&contact_side=out');
        html(panel, 'a', 'Инциденты · ' + result.incidents, result.incidents_url);
        const show = html(panel, 'button', 'Показать его связи');
        show.type = 'button';
        show.addEventListener('click', () => load({email: peer.email, card: peer.card}, 1));
        panel.parentElement.scrollTop = 0;
      });
    }

    function appendPeers(page) {
      for (const peer of page.top) {
        const row = html(list, 'div', '');
        row.className = 'catalog-peer';
        row.title = title(peer);
        const head = html(row, 'div', '');
        head.className = 'catalog-peer-label';
        if (peer.card) html(head, 'a', peer.label, peer.card);
        else html(head, 'span', peer.label);
        html(head, 'a', peer.count, peer.messages_url).setAttribute('aria-label', 'Переписка · ' + title(peer));
        const show = html(row, 'button', 'Сведения о связи');
        show.type = 'button';
        show.addEventListener('click', () => details(peer));
      }
      offset += page.top.length;
      more.hidden = !page.more;
    }

    function place() {
      points.forEach(({x, y}, i) => {
        nodes[i].setAttribute('transform', 'translate(' + x + ' ' + y + ')');
        if (i) {
          const line = lines[i - 1];
          for (const [key, val] of Object.entries({x1: points[0].x, y1: points[0].y, x2: x, y2: y}))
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

    function render() {
      back.disabled = !history.length;
      panel.hidden = true;
      panel.parentElement.scrollTop = 0;
      list.replaceChildren();
      offset = 0;
      appendPeers(data);
      svg.replaceChildren();
      lines = data.top.map(peer => svgNode(svg, 'line', {stroke: 'currentColor', opacity: .3,
        'stroke-width': 1 + 5 * peer.width / 100}));
      nodes = [null, ...data.top].map((peer, i) => {
        const group = svgNode(svg, 'g', {'data-index': i});
        const label = peer ? title(peer) : data.label + ' · ' + data.emails.join(', ');
        svgNode(group, 'title', {}, label);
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
      reset();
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
})();
