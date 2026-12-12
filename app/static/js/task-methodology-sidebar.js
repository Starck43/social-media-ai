(() => {
    const grid = document.querySelector("[data-task-workspace-grid]");
    const sidebar = document.querySelector("[data-methodology-sidebar]");
    if (!grid || !sidebar) return;

    const taskCard = document.querySelector("[data-task-card]");
    const taskId = taskCard ? taskCard.dataset.taskCard : "";
    const storageKey = `task_methodology_sidebar_${taskId || "default"}`;
    const toggleBtn = document.querySelector("[data-methodology-toggle]");
    const closeBtn = sidebar.querySelector("[data-methodology-close]");

    function setSidebarOpen(open, persist = true) {
        const isOpen = Boolean(open);
        grid.classList.toggle("has-open-sidebar", isOpen);
        sidebar.hidden = !isOpen;
        if (toggleBtn) {
            toggleBtn.setAttribute("aria-expanded", isOpen ? "true" : "false");
        }
        if (persist) {
            try {
                window.localStorage.setItem(storageKey, isOpen ? "open" : "closed");
            } catch (_) {
                // Ignore storage errors in private mode.
            }
        }
    }

    try {
        const saved = window.localStorage.getItem(storageKey);
        if (saved === "closed") {
            setSidebarOpen(false, false);
        } else {
            setSidebarOpen(true, false);
        }
    } catch (_) {
        setSidebarOpen(true, false);
    }

    if (toggleBtn) {
        toggleBtn.addEventListener("click", () => {
            setSidebarOpen(sidebar.hidden);
        });
    }
    if (closeBtn) {
        closeBtn.addEventListener("click", () => {
            setSidebarOpen(false);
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
