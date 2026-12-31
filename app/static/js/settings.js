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

  const avatarDialog = document.getElementById("account-avatar-dialog");
  if (avatarDialog) {
    // Uppercasing two characters may produce four or more glyphs; even two
    // CJK glyphs can be wider than ordinary Latin initials. Observe intrinsic
    // text size as well as the tile, so loaded fonts, text zoom and reopening a
    // previously hidden preview all refit without changing the initials.
    const initials = [...document.querySelectorAll("[data-avatar-initials]")];
    const fitInitials = () => {
      for (const text of initials) {
        const tile = text.parentElement;
        const width = text.offsetWidth, height = text.offsetHeight;
        if (!tile.clientWidth || !tile.clientHeight || !width || !height) continue;
        // Transform preserves the measured layout size, preventing a resize
        // feedback loop, and the parent's clip keeps overflow out of the page.
        const scale = Math.min(1, tile.clientWidth * .9 / width,
          tile.clientHeight * .85 / height);
        text.style.setProperty("--avatar-initials-fit", scale);
      }
    };
    if (initials.length) {
      if (typeof ResizeObserver === "function") {
        const observer = new ResizeObserver(fitInitials);
        for (const text of initials) {
          observer.observe(text);
          observer.observe(text.parentElement);
        }
      } else {
        window.addEventListener("resize", fitInitials);
        avatarDialog.addEventListener("toggle", fitInitials);
      }
      document.fonts?.ready.then(fitInitials);
      fitInitials();
    }
    const file = avatarDialog.querySelector("#account-avatar-file");
    const picker = avatarDialog.querySelector("[data-avatar-choose]");
    const save = avatarDialog.querySelector('[form="account-avatar-upload"]');
    const status = avatarDialog.querySelector("#account-avatar-status");
    const error = avatarDialog.querySelector("#account-avatar-file-error");
    const currentAvatar = avatarDialog.querySelector("[data-avatar-current]");
    const pendingFile = avatarDialog.querySelector("[data-avatar-pending]");
    const reset = avatarDialog.querySelector("[data-avatar-reset]");
    if (reset && typeof window.uiConfirm === "function" && document.querySelector("#ui-confirm")?.showModal) {
      reset.disabled = false;
    }
    const hint = status.textContent;
    const choiceLabel = picker.querySelector("[data-avatar-choice-label]");
    const originalLabel = choiceLabel.textContent;
    const limit = Number(file.dataset.maxBytes);
    const types = new Set(["image/png", "image/jpeg", "image/webp", "image/gif", "image/avif",
      "image/bmp", "image/x-icon", "image/vnd.microsoft.icon", "image/svg+xml"]);
    let pending = null, imageUrl = null;
    const clear = () => {
      pending?.abort();
      pending = null;
      pendingFile.replaceChildren();
      if (imageUrl) URL.revokeObjectURL(imageUrl);
      imageUrl = null;
      currentAvatar.hidden = false;
      pendingFile.hidden = true;
      save.disabled = true;
      status.textContent = hint;
      choiceLabel.textContent = originalLabel;
      error.hidden = true;
      error.textContent = "";
      picker.setAttribute("aria-describedby", status.id);
    };
    const reject = message => {
      clear();
      file.value = "";
      error.textContent = message;
      error.hidden = false;
      picker.setAttribute("aria-describedby", error.id);
    };
    const refresh = async () => {
      clear();
      const selected = file.files[0];
      if (!selected) return;
      if (!selected.size) return reject("Файл пуст. Выберите другой.");
      if (selected.size > limit) return reject(`Файл больше ${limit / 1024} КБ. Выберите другой.`);

      // Never create an image from local bytes. The preview route applies the
      // same bounds and sanitization as Save, but never writes the portrait.
      const job = new AbortController();
      pending = job;
      const active = () => pending === job && avatarDialog.open && selected === file.files[0];
      status.textContent = "Проверяем файл…";
      try {
        const response = await fetch(file.form.dataset.previewUrl, {
          method: "POST", body: new FormData(file.form), credentials: "same-origin",
          signal: job.signal, redirect: "error", cache: "no-store",
        });
        if (!response.ok) {
          const reason = await response.json().catch(() => ({}));
          const fallback = response.status === 401 || response.status === 403
            ? "Сессия истекла. Обновите страницу." : "Не удалось проверить файл. Выберите его ещё раз.";
          if (active()) reject(reason.detail || fallback);
          return;
        }
        const blob = await response.blob();
        if (!active()) return;
        if (!types.has(blob.type) || !blob.size) return reject("Не удалось открыть предпросмотр.");
        const img = new Image();
        img.alt = "Предпросмотр аватара";
        imageUrl = URL.createObjectURL(blob);
        img.src = imageUrl;
        await img.decode();
        if (!active()) return;
        pendingFile.replaceChildren(img);
        pendingFile.hidden = false;
        currentAvatar.hidden = true;
        const name = document.createElement("span");
        name.textContent = selected.name;
        status.replaceChildren(name, ` · ${Math.max(1, Math.ceil(selected.size / 1024))} КБ`);
        choiceLabel.textContent = "Заменить файл";
        picker.setAttribute("aria-describedby", status.id);
        save.disabled = false;
      } catch {
        if (active()) reject("Не удалось открыть предпросмотр. Выберите файл ещё раз.");
      }
    };
    picker.addEventListener("click", () => file.click());
    file.addEventListener("change", refresh);
    avatarDialog.addEventListener("close", () => {
      if (avatarDialog.open) return;
      file.value = "";
      clear();
    });
    window.addEventListener("pagehide", () => { file.value = ""; clear(); });
    if (avatarDialog.hasAttribute("data-avatar-retry") && location.hash === "#account-avatar-error") {
      // Wait until the browser has finished restoring fragment navigation;
      // otherwise it can take focus back from the reopened editor.
      window.addEventListener("pageshow", () => {
        history.replaceState(history.state, "", location.pathname + location.search);
        document.querySelector('[data-dialog-open="account-avatar-dialog"]')?.click();
      }, {once: true});
    }
  }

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

  const columnsFor = (width) => (width >= 850 ? 3 : width >= 560 ? 2 : 1);

  // Keep compact cards aligned across the independently laid out columns.
  const equalizeRows = (visible, count) => {
    for (const card of visible) card.style.minHeight = "";
    for (let start = 0; count > 1 && start < visible.length; start += count) {
      const row = visible.slice(start, start + count);
      if (row.length < 2) break;
      const tallest = Math.ceil(Math.max(...row.map((card) => card.getBoundingClientRect().height)));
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
  let changed = null;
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
    const state = event.detail.state || (event.detail.verified ? "connected" : null);
    changed = state && cards.includes(event.target) ? {card: event.target, state} : null;
  });
  connectionDialog?.addEventListener("app:shell-dialog-open", () => { changed = null; mailReplacement = null; });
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
    if (!changed) return;
    const {card, state} = changed;
    changed = null;
    const badge = {
      connected: ["ok", card.dataset.connectorPlatform === "telegram" ? "Доступ разрешён" : "Подключено"],
      saved: ["warn", "Доступ не подтверждён"],
      add: ["idle", "Не подключён"],
      renew: ["warn", "Требуется обновить доступ"],
      unavailable: ["idle", "Недоступно"],
    }[state];
    if (!badge) return;
    const marker = document.createElement("span");
    marker.className = "settings-connector-pill settings-connector-pill--" + badge[0];
    marker.textContent = badge[1];
    card.querySelector(".settings-connector-badge-wrap")?.replaceChildren(marker);
    card.classList.toggle("settings-connector-card--active", state === "connected");
    if (card.hasAttribute("data-connection-action")) {
      if (state === "unavailable") delete card.dataset.connectionAction;
      else card.dataset.connectionAction = state === "add" ? "Подключить" : "Проверить";
    }
    if (!attentionCards.has(card) || !["connected", "add"].includes(state)) return;
    const opener = card.querySelector("[data-source-connect]");
    const restoreFocus = document.activeElement === opener;
    opener?.removeAttribute("aria-describedby");
    card.querySelector("[data-connector-attention-action]")?.remove();
    card.removeAttribute("data-connector-attention");
    card.querySelector(".settings-connector-attention-reason")?.remove();
    attentionCards.delete(card);
    updateSections();
    if (restoreFocus) {
      (card.hidden ? searchInput : card.querySelector("[data-source-connect]"))?.focus({preventScroll: true});
    }
  });

  const revealConnector = (card) => {
    if (!card) return;
    if (card.hidden) resetBtn?.click();
    const opener = card.querySelector("[data-source-connect]");
    opener?.focus({preventScroll: true});
    card.scrollIntoView({block: "nearest"});
    if (opener && !connectionDialog?.open) opener.click();
  };
  const openConnector = () => {
    if (connectionDialog?.dataset.connectReturning === location.hash) return;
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
      const ordered = actions;
      options.replaceChildren();
      for (const card of ordered) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ui-button ui-button-soft";
        button.textContent = card.dataset.connectionAction + " " + card.querySelector(".settings-connector-title").textContent.trim();
        button.addEventListener("click", () => {
          dock.querySelector("[data-chat-dock-close]").click();
          revealConnector(card);
        });
        options.append(button);
      }
      help.hidden = !ordered.length;
    };
    document.querySelector("[data-chat-dock-toggle]")?.addEventListener("click", suggest);
    suggest();
  }
  updateSections();
  // All deferred handlers (including the dialog loader) must be installed first.
  if (document.readyState !== "complete") document.addEventListener("DOMContentLoaded", openConnector, {once: true});
  else queueMicrotask(openConnector);
  window.addEventListener("hashchange", openConnector);
})();
