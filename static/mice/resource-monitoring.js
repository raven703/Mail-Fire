/* Global resource-table sorting and inline history survive HTMX polling. */
(() => {
  "use strict";
  const storageKey = "mice.resources.table-sort";
  const columns = ["name", "state", "cpu", "ram", "ramPercent", "peak", "pids", "oom", "kill"];
  const textColumns = new Set(["name", "state"]);
  const collator = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });
  const numeric = value => value == null || String(value).trim() === "" || !Number.isFinite(Number(value))
    ? null : Number(value);

  function preference(value) {
    try {
      const parsed = JSON.parse(value);
      if (columns.includes(parsed?.column) && ["asc", "desc"].includes(parsed.direction)) return parsed;
    } catch (_) { /* invalid or unavailable preference */ }
    return { column: "name", direction: "asc" };
  }

  function nextSort(previous, column) {
    if (!columns.includes(column)) return previous;
    return {
      column,
      direction: previous.column === column ? (previous.direction === "asc" ? "desc" : "asc")
        : (textColumns.has(column) ? "asc" : "desc"),
    };
  }

  function sortedRows(rows, sort) {
    const sign = sort.direction === "asc" ? 1 : -1;
    return Array.from(rows).sort((a, b) => {
      const byName = collator.compare(a.dataset.name, b.dataset.name);
      const left = a.dataset[sort.column], right = b.dataset[sort.column];
      if (textColumns.has(sort.column)) return sign * collator.compare(left, right) || byName;
      const x = numeric(left), y = numeric(right);
      // Unavailable values stay at the bottom in both directions. Zero is valid.
      if (x === null || y === null) return x === y ? byName : x === null ? 1 : -1;
      return sign * (x - y) || byName;
    });
  }

  function historyData(rows, key) {
    const points = Array.from(rows).reverse().map(row => {
      const raw = numeric(row.dataset[key]);
      return { at: numeric(row.dataset.at), value: raw === null ? null : key === "ram" ? raw / 1048576 : raw };
    });
    const valid = points.filter(point => point.value !== null);
    if (!valid.length) return null;
    const values = valid.map(point => point.value);
    const peak = Math.max(...values);
    const max = Math.max(key === "cpu" ? 100 : 1, peak);
    const times = points.map(point => point.at).filter(at => at !== null);
    const first = Math.min(...times), last = Math.max(...times);
    const x = (point, i) => 8 + 404 * (times.length === points.length && last > first
      ? (point.at - first) / (last - first) : points.length > 1 ? i / (points.length - 1) : .5);
    const y = point => 100 - 92 * Math.max(0, point.value) / max;
    let path = "", connected = false;
    const dots = [];
    points.forEach((point, i) => {
      if (point.value === null) { connected = false; return; }
      const xy = [x(point, i), y(point)];
      path += (connected ? " L" : " M") + xy.map(n => n.toFixed(2)).join(" ");
      dots.push(xy);
      connected = true;
    });
    return { path, dots, max, peak, mean: values.reduce((a, b) => a + b, 0) / values.length };
  }

  // Pure helpers are also exercised by the dependency-free Node regression tests.
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { preference, nextSort, sortedRows, historyData };
    return;
  }

  function readPreference() {
    try { return preference(localStorage.getItem(storageKey)); } catch (_) { return preference(null); }
  }
  let sort = readPreference();
  let selected = null;
  let swapState = null;
  let renderedRoot = null;
  const page = () => document.querySelector("#monitor-live .resource-page");
  const rows = root => root.querySelectorAll("[data-resource-row]");
  const svgNS = "http://www.w3.org/2000/svg";
  function svgNode(name, attrs) {
    const node = document.createElementNS(svgNS, name);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
  }

  function renderCharts(detail) {
    const wrapper = detail.querySelector("[data-resource-charts]");
    if (!wrapper || !wrapper.hidden) return;
    const source = detail.querySelectorAll("[data-resource-history-row]");
    for (const key of ["cpu", "ram"]) {
      const target = wrapper.querySelector('[data-resource-chart="' + key + '"]');
      const stats = wrapper.querySelector('[data-chart-stats="' + key + '"]');
      const data = historyData(source, key);
      if (!data) { target.textContent = "Нет замеров"; continue; }
      const format = n => new Intl.NumberFormat("ru", { maximumFractionDigits: 1 }).format(n);
      stats.textContent = "среднее " + format(data.mean) + " · пик " + format(data.peak);
      const graph = svgNode("svg", { viewBox: "0 0 420 108", role: "img", "aria-label": "История " + key.toUpperCase() });
      for (const y of [8, 54, 100]) graph.append(svgNode("line", { x1: 8, x2: 412, y1: y, y2: y, class: "resource-chart-grid" }));
      graph.append(svgNode("path", { d: data.path, class: "resource-chart-line resource-chart-" + key }));
      for (const [x, y] of data.dots) graph.append(svgNode("circle", { cx: x, cy: y, r: 2, class: "resource-chart-dot resource-chart-" + key }));
      target.append(graph);
      const scale = document.createElement("small");
      scale.className = "muted";
      const start = source[source.length - 1]?.cells[0]?.textContent;
      const end = source[0]?.cells[0]?.textContent;
      scale.textContent = "Шкала: 0–" + format(data.max) + (key === "cpu" ? "%" : " МиБ") +
        (start && end ? " · " + start + " — " + end : "");
      target.append(scale);
    }
    wrapper.hidden = false;
  }

  function applySelection(root) {
    const bank = root.querySelector("[data-resource-history-bank]");
    const expanded = root.querySelector("[data-resource-expanded]");
    const previous = expanded?.querySelector("details");
    const currentRow = Array.from(rows(root)).find(row => row.dataset.name === selected);
    const detail = selected && document.getElementById("resource-" + selected);
    if (previous && previous !== detail) {
      previous.open = false;
      bank.append(previous);
      expanded.remove();
    }
    for (const row of rows(root)) {
      const active = row === currentRow && !!detail && root.contains(detail);
      row.classList.toggle("resource-selected", active);
      row.querySelector("[data-resource-diagnostic]").setAttribute("aria-expanded", String(active));
    }
    if (!currentRow || !detail || !root.contains(detail)) { selected = null; return; }
    let expandedRow = root.querySelector("[data-resource-expanded]");
    if (!expandedRow) {
      expandedRow = document.createElement("tr");
      expandedRow.dataset.resourceExpanded = "";
      const cell = document.createElement("td");
      cell.colSpan = root.querySelector("[data-resource-column]").parentElement.cells.length;
      cell.append(detail);
      expandedRow.append(cell);
    }
    detail.open = true;
    currentRow.after(expandedRow);
    renderCharts(detail);
  }

  function apply(root) {
    if (!root) return;
    renderedRoot = root;
    root.querySelector("[data-resource-history-bank]").hidden = true;
    const body = root.querySelector("[data-resource-body]");
    sortedRows(rows(root), sort).forEach(row => body.append(row));
    for (const th of root.querySelectorAll("[data-resource-column]")) {
      const active = th.dataset.resourceColumn === sort.column;
      th.setAttribute("aria-sort", active ? (sort.direction === "asc" ? "ascending" : "descending") : "none");
      th.querySelector("[data-sort-arrow]").textContent = active ? (sort.direction === "asc" ? "↑" : "↓") : "↕";
    }
    applySelection(root);
  }

  document.body.addEventListener("click", event => {
    const root = page();
    if (!root) return;
    const heading = event.target.closest("[data-resource-sort]");
    if (heading && root.contains(heading)) {
      event.preventDefault();
      sort = nextSort(sort, heading.dataset.resourceSort);
      try { localStorage.setItem(storageKey, JSON.stringify(sort)); } catch (_) { /* private browsing */ }
      apply(root);
      return;
    }
    const link = event.target.closest("[data-resource-diagnostic]");
    if (!link || !root.contains(link)) return;
    event.preventDefault();
    const name = link.closest("[data-resource-row]").dataset.name;
    selected = selected === name ? null : name;
    applySelection(root);
  });

  document.body.addEventListener("toggle", event => {
    const root = page(), node = event.target;
    if (root && node.matches?.("details.resource-item") && root.contains(node) &&
        node.id === "resource-" + selected && !node.open) {
      const name = selected;
      selected = null;
      applySelection(root);
      Array.from(rows(root)).find(row => row.dataset.name === name)
        ?.querySelector("[data-resource-diagnostic]")?.focus({ preventScroll: true });
    }
  }, true);

  document.body.addEventListener("htmx:beforeSwap", event => {
    const root = page();
    if (event.detail.target?.id !== "monitor-live" || !root) return;
    const scroll = root.querySelector(".resource-table-scroll");
    const active = document.activeElement;
    swapState = {
      help: root.querySelector("#resource-help").open,
      left: scroll.scrollLeft, top: scroll.scrollTop,
      sortFocus: root.contains(active) ? active.dataset.resourceSort : null,
      serviceFocus: root.contains(active) && active.matches("[data-resource-diagnostic]") ? active.closest("[data-resource-row]").dataset.name : null,
    };
  });
  document.body.addEventListener("htmx:afterSwap", event => {
    const root = page();
    if (!root) { renderedRoot = selected = swapState = null; return; }
    if (root === renderedRoot) return;
    // Navigation between application tabs can replace #mice-content, not
    // just the poll target. Initialize the table after both kinds of swap.
    if (event.detail.target?.id !== "monitor-live") { selected = swapState = null; }
    apply(root);
    if (swapState) {
      root.querySelector("#resource-help").open = swapState.help;
      const scroll = root.querySelector(".resource-table-scroll");
      scroll.scrollLeft = swapState.left;
      scroll.scrollTop = swapState.top;
      if (swapState.sortFocus) Array.from(root.querySelectorAll("[data-resource-sort]"))
        .find(node => node.dataset.resourceSort === swapState.sortFocus)?.focus({ preventScroll: true });
      if (swapState.serviceFocus) Array.from(rows(root))
        .find(row => row.dataset.name === swapState.serviceFocus)?.querySelector("[data-resource-diagnostic]")?.focus({ preventScroll: true });
      swapState = null;
    }
  });
  document.body.addEventListener("htmx:historyRestore", () => {
    const root = page();
    if (root === renderedRoot) return;
    selected = swapState = null;
    renderedRoot = null;
    apply(root);
  });
  apply(page());
})();
