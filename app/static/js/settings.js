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
  if (!grid) return;

  const filterTabs = Array.from(document.querySelectorAll("[data-connector-filter]"));
  const searchInput = document.querySelector("[data-connectors-search]");
  const emptyState = document.querySelector("[data-connectors-empty]");
  const resetBtn = document.querySelector("[data-connectors-reset]");
  const cards = Array.from(grid.querySelectorAll("[data-connector-platform]"));
  let activeCategory = "all";
  let columnCount = 0;

  // Every card starts collapsed to icon + name + description + status; the header
  // button expands the setup block and only pushes down the cards of its column.
  for (const toggle of grid.querySelectorAll("[data-connector-toggle]")) {
    const body = document.getElementById(toggle.getAttribute("aria-controls") || "");
    if (!body) continue;
    toggle.addEventListener("click", () => {
      const expanded = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      body.hidden = expanded;
    });
  }

  const columnsFor = (width) => (width >= 840 ? 3 : width >= 560 ? 2 : 1);

  // Stable columns: a card keeps its column while filtering, resizing or expanding,
  // so an expansion never reflows the whole grid.
  const layoutColumns = () => {
    const count = columnsFor(grid.clientWidth || 0);
    columnCount = count;
    const columns = [];
    for (let index = 0; index < count; index += 1) {
      const column = document.createElement("div");
      column.className = "settings-connectors-col";
      columns.push(column);
    }
    const visible = cards.filter((card) => !card.hidden);
    visible.forEach((card, index) => columns[index % count].append(card));
    const hidden = cards.filter((card) => card.hidden);
    grid.setAttribute("data-connector-columns", String(count));
    grid.replaceChildren(...columns, ...hidden);
  };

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
    layoutColumns();
    if (emptyState) {
      emptyState.hidden = visibleCount > 0;
    }
  };

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      if (columnsFor(grid.clientWidth || 0) !== columnCount) applyFilter();
    }).observe(grid);
  }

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

  applyFilter();
})();
