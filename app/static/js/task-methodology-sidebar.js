(() => {
    const grid = document.querySelector("[data-task-workspace-grid]");
    const sidebar = document.querySelector("[data-methodology-sidebar]");
    if (!grid || !sidebar) return;

    const taskCard = document.querySelector("[data-task-card]");
    const taskId = taskCard ? taskCard.dataset.taskCard : "";
    const storageKey = `task_methodology_sidebar_${taskId || "default"}`;
    const toggleBtn = document.querySelector("[data-methodology-toggle]");
    const closeBtn = sidebar.querySelector("[data-methodology-close]");

    const layer = sidebar.closest(".task-instructions-layer");
    const embedded = window.self !== window.top;
    const wide = window.matchMedia("(min-width: 56rem)");

    // Use one copy of the forms: a non-modal grid column or a native modal
    // sheet. Moving between layouts must not reset edited fields.
    function syncLayer() {
        const modal = layer.matches(":modal");
        if (layer.open && (sidebar.hidden || modal === wide.matches)) layer.close();
        if (sidebar.hidden || layer.open) return;
        if (wide.matches) layer.open = true;
        else layer.showModal();
    }

    function setSidebarOpen(open, userAction = true) {
        grid.classList.toggle("has-open-sidebar", open);
        sidebar.hidden = !open;
        toggleBtn?.setAttribute("aria-expanded", String(open));
        syncLayer();
        if (embedded) {
            window.parent.postMessage({ type: "task-editor-instructions", open }, window.location.origin);
        } else if (userAction && wide.matches) {
            try {
                window.localStorage.setItem(storageKey, open ? "open" : "closed");
            } catch (_) { /* Storage is optional. */ }
        }
        if (userAction) (open ? closeBtn : toggleBtn)?.focus({ preventScroll: true });
    }

    // Only the standalone desktop page remembers its docked panel. Opening
    // a task from the list should always show the task first, not an overlay.
    let initiallyOpen = !embedded && wide.matches;
    try {
        initiallyOpen = initiallyOpen && window.localStorage.getItem(storageKey) !== "closed";
    } catch (_) { /* Private browsing. */ }
    setSidebarOpen(initiallyOpen, false);
    toggleBtn?.addEventListener("click", () => setSidebarOpen(sidebar.hidden));
    closeBtn?.addEventListener("click", () => setSidebarOpen(false));
    layer.addEventListener("cancel", (event) => {
        event.preventDefault();
        setSidebarOpen(false);
    });
    wide.addEventListener("change", () => {
        const focused = document.activeElement;
        syncLayer();
        if (sidebar.hidden) return;
        if (sidebar.contains(focused)) focused.focus({ preventScroll: true });
        else closeBtn?.focus({ preventScroll: true });
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || event.defaultPrevented || sidebar.hidden) return;
        if (document.querySelector("dialog:modal:not(.task-instructions-layer)")) return;
        event.preventDefault();
        setSidebarOpen(false);
    });
    if (embedded) {
        window.addEventListener("message", (event) => {
            if (event.origin !== window.location.origin || event.source !== window.parent) return;
            if (event.data?.type === "task-editor-hide-instructions") setSidebarOpen(false);
        });
    }

    // 3-stop thinking effort slider
    const effortValues = ["low", "medium", "high"];
    const effortLabels = { low: "Быстрый", medium: "Сбалансированный", high: "Глубокий" };
    const effortSlider = sidebar.querySelector("[data-effort-slider]");
    const effortInput = sidebar.querySelector("[data-effort-input]");
    const effortBadge = sidebar.querySelector("[data-effort-badge]");

    function applyEffortIndex(idx) {
        const clamped = Math.max(0, Math.min(2, Number(idx) || 0));
        const val = effortValues[clamped];
        if (effortSlider) effortSlider.value = String(clamped);
        if (effortInput) effortInput.value = val;
        if (effortBadge) {
            effortBadge.textContent = effortLabels[val] || val;
            effortBadge.dataset.tone = val;
        }
    }

    if (effortSlider) {
        effortSlider.addEventListener("input", () => applyEffortIndex(effortSlider.value));
        sidebar.querySelectorAll("[data-effort-stop]").forEach((btn) => {
            btn.addEventListener("click", () => applyEffortIndex(btn.dataset.effortStop));
        });
    }

    // 3-stop toxicity slider
    const toxLabels = { low: "Чувствительный", medium: "Сбалансированный", high: "Только критичная" };
    const toxSlider = sidebar.querySelector("[data-tox-slider]");
    const toxInput = sidebar.querySelector("[data-tox-input]");
    const toxBadge = sidebar.querySelector("[data-tox-badge]");

    if (toxSlider) {
        toxSlider.addEventListener("input", () => {
            const clamped = Math.max(0, Math.min(2, Number(toxSlider.value) || 0));
            const val = effortValues[clamped];
            if (toxInput) toxInput.value = val;
            if (toxBadge) {
                toxBadge.textContent = toxLabels[val] || val;
                toxBadge.dataset.tone = val;
            }
        });
    }

    // Toggle contextual scope subblocks when analysis direction checkboxes change
    sidebar.querySelectorAll("[data-analysis-checkbox]").forEach((cb) => {
        cb.addEventListener("change", () => {
            const block = sidebar.querySelector(`[data-scope-block="${cb.dataset.analysisCheckbox}"]`);
            if (block) block.hidden = !cb.checked;
        });
    });

    // Ownership radio cards: task_override vs update_scenario
    const otherTasksBox = sidebar.querySelector("[data-other-tasks-sync]");
    const modeRadios = sidebar.querySelectorAll("[data-save-mode-radio]");
    function syncOwnershipCards() {
        let selectedMode = "task_override";
        modeRadios.forEach((radio) => {
            const card = radio.closest("[data-save-mode-card]");
            if (card) card.classList.toggle("is-selected", radio.checked);
            if (radio.checked) selectedMode = radio.value;
        });
        if (otherTasksBox) {
            otherTasksBox.hidden = selectedMode !== "update_scenario";
        }
    }
    modeRadios.forEach((radio) => {
        radio.addEventListener("change", syncOwnershipCards);
    });
    syncOwnershipCards();
})();
