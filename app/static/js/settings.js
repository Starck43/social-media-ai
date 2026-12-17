/* Adapt the settings menu and filter connector cards. */
(() => {
  if (location.hash === "#account-notifications" && new URLSearchParams(location.search).get("tab") === "account") {
    location.replace("?tab=notifications#account-notifications");
    return;
  }
  if (location.hash === "#account-telegram-auth") {
    location.replace(document.querySelector('[href*="tab=connections"]') ?
      "?tab=connections#conn-ws-telegram" : "/web/settings/telegram-accounts");
    return;
  }
  const menu = document.querySelector(".settings-menu");
  if (menu) {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const syncMenu = () => {
      menu.open = desktop.matches;
    };
    syncMenu();
    desktop.addEventListener("change", syncMenu);
  }

  // Never enable a paid action if the shared confirmation shell failed to load.
  if (typeof window.uiConfirm === "function" && document.querySelector("#ui-confirm")?.showModal) {
    for (const button of document.querySelectorAll("#maintenance-payers button[type=submit]")) {
      button.disabled = false;
    }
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

  const columnsFor = (width) => (width >= 560 ? 2 : 1);

  // Collapsed cards in one row share the tallest height, so the grid reads as neat
  // rows; an expanded card grows on its own and only moves its column.
  const equalizeRows = (visible, count) => {
    for (const card of cards) card.style.minHeight = "";
    if (count < 2) return;
    for (let start = 0; start < visible.length; start += count) {
      const row = visible.slice(start, start + count);
      if (row.length < 2) continue;
      const collapsed = row.filter((card) => card.querySelector(".settings-connector-body")?.hidden);
      if (collapsed.length === 0) continue;
      const tallest = Math.ceil(
        Math.max(...collapsed.map((card) => card.getBoundingClientRect().height)),
      );
      for (const card of row) card.style.minHeight = `${tallest}px`;
    }
  };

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
    equalizeRows(visible, count);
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

  let gridWidth = Math.round(grid.clientWidth || 0);
  if (typeof ResizeObserver !== "undefined") {
    // Re-flow only when the column count or the width changes: equalizing heights
    // changes the grid's height, and that must not trigger another pass.
    new ResizeObserver(() => {
      const width = Math.round(grid.clientWidth || 0);
      if (columnsFor(width) !== columnCount || width !== gridWidth) {
        gridWidth = width;
        applyFilter();
      }
    }).observe(grid);
  }

  // Late webfonts and icons change the measured heights, so size the rows again
  // once the page has settled.
  if (document.readyState !== "complete") {
    window.addEventListener("load", applyFilter, { once: true });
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

  const revealConnector = (card) => {
    if (!card) return;
    if (card.hidden) resetBtn?.click();
    const toggle = card.querySelector("[data-connector-toggle]");
    if (toggle?.getAttribute("aria-expanded") === "false") toggle.click();
    toggle?.focus({ preventScroll: true });
    card.scrollIntoView({ block: "start" });
  };
  const openConnector = () => revealConnector(cards.find((item) => item.id && "#" + item.id === window.location.hash));

  // Use only the permitted actions rendered on this page. No form values go to chat.
  const help = document.querySelector("[data-connection-help]");
  if (help) {
    const options = help.querySelector("[data-connection-options]");
    const dock = help.closest("[data-chat-dock]");
    const actions = cards.filter((card) => card.dataset.connectionAction);
    const suggest = () => {
      const expanded = actions.find((card) => !card.hidden && card.querySelector('[data-connector-toggle][aria-expanded="true"]'));
      const ordered = expanded ? [expanded, ...actions.filter((item) => item !== expanded)] : actions;
      options.replaceChildren();
      for (const card of ordered) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ui-button ui-button-soft";
        button.textContent = card.dataset.connectionAction + " " + card.querySelector(".settings-connector-title").textContent.trim();
        button.addEventListener("click", () => {
          dock.querySelector("[data-chat-dock-close]").click();
          revealConnector(card);
          card.querySelector("[data-source-connect]")?.click();
        });
        options.append(button);
      }
      help.hidden = !ordered.length;
    };
    document.querySelector("[data-chat-dock-toggle]")?.addEventListener("click", suggest);
    suggest();
  }
  applyFilter();
  openConnector();
  window.addEventListener("hashchange", openConnector);
})();
