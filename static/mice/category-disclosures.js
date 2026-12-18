/* Persist category group disclosure choices by user and stable group name. */
(() => {
  "use strict";
  const selector = "details[data-category-group-disclosure]";
  const root = () => document.getElementById("mice-content");
  const initialized = new WeakMap();
  const fallback = new Map();

  function storageKey(node, content) {
    const user = content.dataset.workspaceUser;
    if (!user) return null;
    // The full group name is stable across search, filters and editor navigation.
    return "mice.category-disclosures.v1." + encodeURIComponent(user) + "." +
      encodeURIComponent(node.dataset.categoryGroupDisclosure);
  }

  function read(key) {
    if (!key) return undefined;
    try {
      const value = localStorage.getItem(key);
      if (value === "1" || value === "0") return value === "1";
    } catch (_) { /* Storage may be disabled. */ }
    return fallback.get(key);
  }

  function write(key, open) {
    if (!key) return;
    fallback.set(key, open);
    try { localStorage.setItem(key, open ? "1" : "0"); } catch (_) { /* Keep in-memory preference. */ }
  }

  function restore() {
    const content = root();
    if (!content) return;
    for (const node of content.querySelectorAll(selector)) {
      if (initialized.has(node)) continue;
      const key = storageKey(node, content);
      const saved = read(key);
      if (typeof saved === "boolean") node.open = saved;
      // Restoring .open can itself queue a toggle event. Do not write it back.
      initialized.set(node, { key, open: node.open });
    }
  }

  function remember(node) {
    const state = initialized.get(node);
    if (!state || state.open === node.open) return;
    state.open = node.open;
    write(state.key, state.open);
  }

  function rememberVisible() {
    const content = root();
    if (content) for (const node of content.querySelectorAll(selector)) remember(node);
  }

  // Native details toggle is non-bubbling, so use capture/delegation.
  document.addEventListener("toggle", event => {
    const node = event.target;
    if (node.matches?.(selector) && root()?.contains(node)) remember(node);
  }, true);
  // A swap/navigation can occur before a queued native toggle is delivered.
  document.addEventListener("htmx:beforeSwap", rememberVisible);
  window.addEventListener("pagehide", rememberVisible);
  document.addEventListener("htmx:afterSwap", restore);
  document.addEventListener("htmx:historyRestore", restore);
  window.addEventListener("pageshow", restore);
  restore();
})();
