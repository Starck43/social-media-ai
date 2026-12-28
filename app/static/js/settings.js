/* Route old bookmarks to the section that owns each setting. */
(() => {
  const menu = document.querySelector(".settings-menu");
  const current = document.querySelector("[data-settings-tab]")?.dataset.settingsTab;
  const linkFor = tab => menu?.querySelector('a[href$="?tab=' + tab + '"]');
  const legacyAnchor = () => {
    const hash = location.hash;
    if (hash === "#account-telegram-auth") {
      location.replace(linkFor("connections") ? "?tab=connections#conn-ws-telegram" : "/web/settings/telegram-accounts");
      return;
    }
    const tab = {
      "#account-password": "account",
      "#account-delete": "account",
      "#account-notifications": "notifications",
      "#account-tariff": "tariff",
      "#maintenance-payers": "tariff",
      "#settings-plans-heading": "tariff",
      "#workspace-limits": "tariff",
      "#settings-digest-targets": "workspace",
      "#result-retention": "workspace",
    }[hash] || (/^#conn-ws-[a-z0-9_]+$/.test(hash) ? "connections" : null);
    if (tab && tab !== current && linkFor(tab)) {
      location.replace("?tab=" + tab + hash);
      return;
    }
    if (hash === "#account-password") document.getElementById("account-password")?.click();
    if (hash === "#settings-plans-heading") document.querySelector('[data-dialog-open="settings-plans"]')?.click();
  };
  document.addEventListener("DOMContentLoaded", legacyAnchor);
  window.addEventListener("hashchange", legacyAnchor);
  document.getElementById("password-dialog")?.addEventListener("close", event => {
    event.target.querySelector("form").reset();
    event.target.querySelector("#password-error")?.remove();
    event.target.querySelector('[name="current_password"]').removeAttribute("aria-describedby");
  });

  if (menu) {
    const desktop = window.matchMedia("(min-width: 1024px)");
    const syncMenu = () => { menu.open = desktop.matches; };
    syncMenu();
    desktop.addEventListener("change", syncMenu);
    menu.addEventListener("keydown", event => {
      if (event.key === "Escape" && !desktop.matches && menu.open) {
        menu.open = false;
        menu.querySelector("summary").focus();
      }
    });
  }

  // Never enable a paid action if the shared confirmation shell failed to load.
  if (typeof window.uiConfirm === "function" && document.querySelector("#ui-confirm")?.showModal) {
    for (const button of document.querySelectorAll("#maintenance-payers button[type=submit]")) {
      button.disabled = false;
    }
  }

  const grid = document.querySelector('[data-p12-connectors="workspace-connectors"]');
  if (!grid) return;

  const section = grid.closest("[data-connectors]") || grid.parentElement;

  const filterTabs = Array.from(section.querySelectorAll("[data-connector-filter]"));
  const searchInput = section.querySelector("[data-connectors-search]");
  const emptyState = section.querySelector("[data-connectors-empty]");
  const resetBtn = section.querySelector("[data-connectors-reset]");
  const attentionSection = section.querySelector("[data-connectors-attention]");
  const attentionCount = section.querySelector("[data-connectors-attention-count]");
  const catalogSection = section.querySelector("[data-connectors-catalog]");
  const catalogTitle = section.querySelector("[data-connectors-catalog-title]");
  const catalogCount = section.querySelector("[data-connectors-catalog-count]");
  const controls = section.querySelector("[data-connectors-controls]");
  const cards = Array.from(section.querySelectorAll("[data-connector-platform]"));
  const attentionCards = new Set(cards.filter(card => card.hasAttribute("data-connector-attention")));
  let activeCategory = "all";
  let columnCount = 0;

  // Each card keeps its own disclosure and forms; the attention action is a
  // sibling of the header toggle so neither control intercepts the other.
  for (const toggle of section.querySelectorAll("[data-connector-toggle]")) {
    const body = document.getElementById(toggle.getAttribute("aria-controls") || "");
    if (!body) continue;
    toggle.addEventListener("click", () => {
      const expanded = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", expanded ? "false" : "true");
      body.hidden = expanded;
    });
  }

  const columnsFor = (width) => (width >= 850 ? 3 : width >= 560 ? 2 : 1);

  // An expanded settings form grows within its column, not across the row.
  const equalizeRows = (visible, count) => {
    for (const card of visible) card.style.minHeight = "";
    for (let start = 0; count > 1 && start < visible.length; start += count) {
      const row = visible.slice(start, start + count);
      if (row.length < 2) break;
      const collapsed = row.filter((card) => !card.querySelector(".settings-connector-body:not([hidden])"));
      if (!collapsed.length) continue;
      const tallest = Math.ceil(Math.max(...collapsed.map((card) => card.getBoundingClientRect().height)));
      for (const card of row) card.style.minHeight = `${tallest}px`;
    }
  };

  const layoutColumns = (visible, hidden) => {
    const count = columnsFor(grid.clientWidth || 0);
    const focus = grid.contains(document.activeElement) ? document.activeElement : null;
    if (count !== columnCount) {
      columnCount = count;
      const columns = Array.from({length: count}, () => {
        const column = document.createElement("div");
        column.className = "settings-connectors-col";
        return column;
      });
      grid.prepend(...columns);
      grid.querySelectorAll(":scope > .settings-connectors-col:nth-child(n+" + (count + 1) + ")")
        .forEach(column => column.replaceWith(...column.children));
      grid.setAttribute("data-connector-columns", String(count));
    }
    const columns = Array.from(grid.querySelectorAll(":scope > .settings-connectors-col"));
    // Move only cards that have changed position, so focus and open details
    // survive filters, width changes, and the move out of attention.
    visible.forEach((card, index) => {
      const column = columns[index % count];
      const before = column.children[Math.floor(index / count)] || null;
      if (before !== card) column.insertBefore(card, before);
    });
    for (const card of hidden) {
      if (card.parentElement !== grid) grid.append(card);
      card.style.minHeight = "";
    }
    equalizeRows(visible, count);
    if (focus?.getClientRects().length && document.activeElement !== focus) {
      focus.focus({preventScroll: true});
    }
  };

  const selectCategory = (category) => {
    activeCategory = category;
    for (const button of filterTabs) {
      const selected = button.dataset.connectorFilter === category;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      if (selected) grid.closest('[role="tabpanel"]')?.setAttribute("aria-labelledby", button.id);
    }
  };

  const applyFilter = () => {
    const query = (searchInput?.value || "").trim().toLowerCase();
    const catalog = cards.filter(card => !attentionCards.has(card));
    const visible = [], hidden = [];
    for (const card of catalog) {
      const matchCategory = activeCategory === "all" || card.dataset.connectorCategory === activeCategory;
      const matchSearch = !query || (card.dataset.connectorSearch || "").includes(query);
      card.hidden = !(matchCategory && matchSearch);
      (card.hidden ? hidden : visible).push(card);
    }
    layoutColumns(visible, hidden);
    if (emptyState) emptyState.hidden = !catalog.length || !!visible.length;
  };

  const updateSections = () => {
    const regular = cards.filter(card => !attentionCards.has(card));
    if (attentionSection) attentionSection.hidden = !attentionCards.size;
    if (attentionCount) attentionCount.textContent = attentionCards.size;
    if (catalogSection) catalogSection.hidden = !regular.length && !!attentionCards.size;
    if (catalogTitle) catalogTitle.textContent = attentionCards.size ? "Остальные сервисы" : "Все сервисы";
    if (catalogCount) catalogCount.textContent = regular.length;
    if (controls) controls.hidden = !regular.length;
    const categories = new Set(["all", ...regular.map(card => card.dataset.connectorCategory)]);
    for (const button of filterTabs) button.hidden = !categories.has(button.dataset.connectorFilter);
    if (!categories.has(activeCategory)) selectCategory("all");
    applyFilter();
  };

  let gridWidth = Math.round(grid.clientWidth || 0);
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      const width = Math.round(grid.clientWidth || 0);
      if (columnsFor(width) !== columnCount || width !== gridWidth) {
        gridWidth = width;
        applyFilter();
      }
    }).observe(grid);
  }
  if (document.readyState !== "complete") {
    window.addEventListener("load", applyFilter, { once: true });
  }

  for (const tab of filterTabs) {
    tab.addEventListener("click", () => {
      selectCategory(tab.dataset.connectorFilter);
      applyFilter();
    });
    tab.addEventListener("keydown", (event) => {
      const tabs = filterTabs.filter(button => !button.hidden);
      const index = tabs.indexOf(tab);
      const next = {
        ArrowLeft: (index - 1 + tabs.length) % tabs.length,
        ArrowRight: (index + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      tabs[next].click();
      tabs[next].focus();
    });
  }
  searchInput?.addEventListener("input", applyFilter);
  resetBtn?.addEventListener("click", () => {
    selectCategory("all");
    if (searchInput) searchInput.value = "";
    applyFilter();
    searchInput?.focus({preventScroll: true});
  });

  // Do not move the live launcher while its modal needs it for focus restore.
  // Only the shared dialog's current successful server response can resolve an item.
  const connectionDialog = document.getElementById("source-connect-dialog");
  let resolvedCard = null;
  let mailReplacement = null;
  // The same server renderer supplies the original and refreshed IMAP tiles.
  // Apply only the last matching successful read, after dialog focus restoration.
  section.addEventListener("settings:mail-projection", event => {
    const replacement = event.detail?.tile;
    const card = event.target;
    mailReplacement = card.matches("[data-mail-card]") && cards.includes(card) &&
      replacement?.matches("[data-mail-card]") && replacement.dataset.connectorPlatform === card.dataset.connectorPlatform
      ? {card, tile: replacement.cloneNode(true)} : null;
  });
  section.addEventListener("settings:connector-status", (event) => {
    resolvedCard = event.detail.verified && attentionCards.has(event.target) ? event.target : null;
  });
  connectionDialog?.addEventListener("app:shell-dialog-open", () => { resolvedCard = null; mailReplacement = null; });
  connectionDialog?.addEventListener("close", () => {
    if (connectionDialog.open) return;
    if (mailReplacement) {
      const {card, tile} = mailReplacement;
      mailReplacement = null;
      const restoreFocus = card.contains(document.activeElement);
      attentionCards.delete(card);
      cards[cards.indexOf(card)] = tile;
      card.replaceWith(tile);
      if (tile.hasAttribute("data-connector-attention")) {
        attentionCards.add(tile);
        section.querySelector("[data-connectors-attention-grid]").append(tile);
      }
      updateSections();
      if (restoreFocus) (tile.hidden ? searchInput : tile.querySelector("[data-source-connect]"))?.focus({preventScroll: true});
      return;
    }
    if (!resolvedCard) return;
    const card = resolvedCard;
    resolvedCard = null;
    const button = card.querySelector("[data-connector-attention-action]");
    const slot = card.querySelector("[data-connector-action-slot]");
    if (!button || !slot) return;
    const restoreFocus = document.activeElement === button;
    button.removeAttribute("data-service-state");
    button.removeAttribute("data-connector-attention-action");
    button.removeAttribute("aria-describedby");
    button.className = "ui-button ui-button-soft";
    button.textContent = "Проверить подключение";
    slot.replaceWith(button);
    card.removeAttribute("data-connector-attention");
    card.classList.add("settings-connector-card--active");
    card.querySelector(".settings-connector-attention-reason")?.remove();
    attentionCards.delete(card);
    updateSections();
    if (restoreFocus) {
      (card.hidden ? searchInput : card.querySelector("[data-connector-toggle]"))?.focus({preventScroll: true});
    }
  });

  const revealConnector = (card) => {
    if (!card) return;
    if (card.hidden) resetBtn?.click();
    const toggle = card.querySelector("[data-connector-toggle]");
    if (toggle?.getAttribute("aria-expanded") === "false") toggle.click();
    (toggle || card.querySelector("[data-source-connect]"))?.focus({ preventScroll: true });
    card.scrollIntoView({ block: "start" });
  };
  const openConnector = () => {
    // The old email link names no provider. Offer the authorized mail cards;
    // do not guess an account or open a provider flow on the user's behalf.
    if (["#conn-ws-email", "#add-email-account"].includes(location.hash) && cards.some(card => card.hasAttribute("data-mail-card"))) {
      if (searchInput) searchInput.value = "";
      selectCategory(filterTabs.some(tab => tab.dataset.connectorFilter === "mail" && !tab.hidden) ? "mail" : "all");
      applyFilter();
      const first = cards.find(card => card.hasAttribute("data-mail-card") && !card.hidden);
      first?.querySelector("[data-source-connect]")?.focus({preventScroll: true});
      first?.scrollIntoView({block: "nearest"});
      return;
    }
    revealConnector(cards.find(item => item.id && "#" + item.id === location.hash));
  };

  // Use only the permitted actions rendered on this page. No form values go to chat.
  const help = document.querySelector("[data-connection-help]");
  if (help) {
    const options = help.querySelector("[data-connection-options]");
    const dock = help.closest("[data-chat-dock]");
    const suggest = () => {
      const actions = cards.filter((card) => card.dataset.connectionAction);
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
  updateSections();
  openConnector();
  window.addEventListener("hashchange", openConnector);
})();
