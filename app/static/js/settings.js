/* Keep implicit Enter on numeric fields distinct from the adjacent model probe, and filter connector cards. */
(() => {
  const menu = document.querySelector(".settings-menu");
  if (menu) {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const syncMenu = () => {
      menu.open = desktop.matches;
    };
    syncMenu();
    desktop.addEventListener("change", syncMenu);
  }

  const form = document.getElementById("agent-settings");
  if (form) {
    form.addEventListener("keydown", (event) => {
      if (
        event.key !== "Enter" ||
        event.isComposing ||
        !(event.target instanceof HTMLInputElement)
      ) {
        return;
      }
      const save = form.querySelector("[data-agent-save]");
      if (!save || save.disabled) return;
      event.preventDefault();
      form.requestSubmit(save);
    });
  }

  const grid = document.querySelector('[data-p12-connectors="workspace-connectors"]');
  const filterTabs = Array.from(document.querySelectorAll("[data-connector-filter]"));
  const searchInput = document.querySelector("[data-connectors-search]");
  const emptyState = document.querySelector("[data-connectors-empty]");
  const resetBtn = document.querySelector("[data-connectors-reset]");
  if (!grid || filterTabs.length === 0) return;

  const cards = Array.from(grid.querySelectorAll("[data-connector-platform]"));
  let activeCategory = "all";

  const applyFilter = () => {
    const query = (searchInput ? searchInput.value : "").trim().toLowerCase();
    let visibleCount = 0;
    for (const card of cards) {
      const cat = card.getAttribute("data-connector-category") || "erp_local";
      const hay = card.getAttribute("data-connector-search") || "";
      const matchCategory = activeCategory === "all" || cat === activeCategory;
      const matchSearch = !query || hay.includes(query);
      const visible = matchCategory && matchSearch;
      card.hidden = !visible;
      if (visible) visibleCount += 1;
    }
    if (emptyState) {
      emptyState.hidden = visibleCount > 0;
    }
  };

  for (const tab of filterTabs) {
    tab.addEventListener("click", () => {
      activeCategory = tab.getAttribute("data-connector-filter") || "all";
      for (const btn of filterTabs) {
        btn.setAttribute("aria-selected", btn === tab ? "true" : "false");
      }
      applyFilter();
    });
  }

  if (searchInput) {
    searchInput.addEventListener("input", applyFilter);
  }

  if (resetBtn) {
    resetBtn.addEventListener("click", () => {
      activeCategory = "all";
      if (searchInput) searchInput.value = "";
      for (const btn of filterTabs) {
        const isAll = btn.getAttribute("data-connector-filter") === "all";
        btn.setAttribute("aria-selected", isAll ? "true" : "false");
      }
      applyFilter();
    });
  }
})();
