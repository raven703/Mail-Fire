/* Preserve open resource diagnostics across HTMX polling without holding stale values. */
(() => {
  let openResources = [];
  document.body.addEventListener("click", (event) => {
    const link = event.target.closest("[data-resource-diagnostic]");
    if (!link) return;
    const detail = document.getElementById(link.hash.slice(1));
    if (detail) detail.open = true;
  });
  document.body.addEventListener("htmx:beforeSwap", (event) => {
    if (event.detail.target?.id !== "monitor-live" ||
        !event.detail.target.querySelector(".resource-page")) return;
    openResources = Array.from(event.detail.target.querySelectorAll("details[data-resource-details][open]"))
      .map((node) => node.id);
  });
  document.body.addEventListener("htmx:afterSwap", (event) => {
    if (event.detail.target?.id !== "monitor-live" ||
        !event.detail.target.querySelector(".resource-page")) return;
    for (const id of openResources) {
      const node = Array.from(event.detail.target.querySelectorAll("details[data-resource-details]"))
        .find((item) => item.id === id);
      if (node) node.open = true;
    }
    openResources = [];
  });
})();
