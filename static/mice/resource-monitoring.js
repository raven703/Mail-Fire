/* Resource presentation preferences and diagnostics survive HTMX polling. */
(() => {
  const key = "mice.resources.view";
  const sortKey = "mice.resources.sort";
  const sorts = ["name", "cpu", "ram", "peak", "oom"];
  const read = (name, fallback) => {
    try { return localStorage.getItem(name) || fallback; } catch (_) { return fallback; }
  };
  const write = (name, value) => {
    try { localStorage.setItem(name, value); } catch (_) { /* private browsing */ }
  };
  let view = read(key, "cards") === "table" ? "table" : "cards";
  let sort = read(sortKey, "name");
  if (!sorts.includes(sort)) sort = "name";
  let openResources = [];
  const page = () => document.querySelector("#monitor-live .resource-page");
  function syncHistory(root) {
    root.querySelectorAll(".resource-history-group").forEach(group => {
      group.classList.toggle("resource-history-open", !!group.querySelector("details[open]"));
    });
  }
  function apply(root) {
    if (!root) return;
    root.classList.add("resource-enhanced");
    root.querySelector(".resource-view-controls").hidden = false;
    root.querySelectorAll("[data-resource-panel]").forEach(panel => {
      panel.hidden = panel.dataset.resourcePanel !== view;
    });
    root.querySelectorAll("[data-resource-view]").forEach(button => {
      button.setAttribute("aria-pressed", String(button.dataset.resourceView === view));
    });
    const select = root.querySelector("[data-resource-sort]");
    select.value = sort;
    select.closest("label").hidden = view !== "table";
    root.querySelectorAll(".resource-compact-table tbody").forEach(body => {
      const rows = Array.from(body.rows);
      const byName = (a,b) => a.dataset.name.localeCompare(b.dataset.name);
      const number = row => row.dataset[sort] === "" ? -Infinity : Number(row.dataset[sort]);
      rows.sort((a,b) => sort === "name" ? byName(a,b) : (number(b)-number(a) || byName(a,b)));
      rows.forEach(row => body.appendChild(row));
    });
    syncHistory(root);
  }
  document.body.addEventListener("click", event => {
    const button = event.target.closest("[data-resource-view]");
    if (button && page()?.contains(button)) {
      view = button.dataset.resourceView;
      write(key, view);
      apply(page());
      return;
    }
    const link = event.target.closest("[data-resource-diagnostic]");
    if (!link || !page()?.contains(link)) return;
    const detail = document.getElementById(link.hash.slice(1));
    if (detail) {
      detail.open = true;
      syncHistory(page());
    }
  });
  document.body.addEventListener("change", event => {
    if (!event.target.matches("[data-resource-sort]") || !page()?.contains(event.target)) return;
    sort = event.target.value;
    write(sortKey, sort);
    apply(page());
  });
  document.body.addEventListener("toggle", event => {
    if (event.target.matches?.("details[data-resource-details]") && page()?.contains(event.target)) {
      syncHistory(page());
    }
  }, true);
  document.body.addEventListener("htmx:beforeSwap", event => {
    if (event.detail.target?.id !== "monitor-live" || !page()) return;
    openResources = Array.from(page().querySelectorAll("details[data-resource-details][open]")).map(node => node.id);
  });
  document.body.addEventListener("htmx:afterSwap", event => {
    if (event.detail.target?.id !== "monitor-live" || !page()) return;
    for (const id of openResources) {
      const node = document.getElementById(id);
      if (node && page().contains(node)) node.open = true;
    }
    openResources = [];
    apply(page());
  });
  apply(page());
})();
