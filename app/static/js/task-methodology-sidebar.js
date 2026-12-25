(() => {
    const grid = document.querySelector("[data-task-workspace-grid]");
    if (!grid) return;
    const sidebar = grid.querySelector("[data-methodology-sidebar]");
    const settings = grid.querySelector("[data-type-sidebar]");
    const root = grid.closest("[data-task-card]");
    const taskId = root?.dataset.taskCard;
    const context = grid.querySelector("[data-task-context-panel]");
    const contextToggle = document.querySelector("[data-task-context-toggle]");
    const contexts = [...grid.querySelectorAll("[data-task-context-tab]")];
    const storageKey = "task_context_sidebar_" + taskId;
    const embedded = window.self !== window.top;
    const wide = window.matchMedia("(min-width: 64rem)");
    const panels = new Map();
    let active = null;
    let desktopOpen = true;
    let tab = root.querySelector("[data-hub-tab-pane]:not([hidden])")?.dataset.hubTabPane;
    const tabContent = () => contexts.find(section =>
        section.dataset.taskContextTab === (tab === "agent" ? "chat" : tab));
    const desiredPanel = () => (tab === "edit" && sidebar ? sidebar : tabContent() && context) || null;
    try {
        desktopOpen = localStorage.getItem(storageKey) !== "closed";
    } catch (_) { /* Optional display preference. */ }

    function syncLayer(panel) {
        const layer = panel.closest("dialog");
        if (layer.open && (panel.hidden || layer.matches(":modal") === wide.matches)) layer.close();
        if (panel.hidden || layer.open) return;
        if (wide.matches) layer.open = true;
        else layer.showModal();
    }

    function showPanel(next, userAction = true, settled = false, afterClose) {
        const previous = active;
        if (!next && previous && userAction && !settled) {
            previous.classList.add("ui-panel-motion", "ui-panel-away");
            const transitions = previous.getAnimations();
            if (transitions.length) {
                Promise.allSettled(transitions.map(animation => animation.finished)).then(() => {
                    if (active === previous && previous.classList.contains("ui-panel-away")) {
                        showPanel(null, true, true, afterClose);
                    }
                });
                return;
            }
        }
        previous?.classList.remove("ui-panel-away");
        active = next;
        grid.classList.toggle("has-open-sidebar", !!active);
        for (const [panel, toggle] of panels) {
            panel.hidden = panel !== active;
            toggle?.setAttribute("aria-expanded", String(!panel.hidden));
            if (panel.hidden) syncLayer(panel);
        }
        if (contextToggle) {
            contextToggle.hidden = !desiredPanel();
            contextToggle.setAttribute("aria-controls", (active || desiredPanel())?.closest("dialog").id || "task-tab-context");
            contextToggle.setAttribute("aria-expanded", String(Boolean(active)));
            contextToggle.setAttribute("aria-label", active ? "Закрыть боковую панель задачи" : "Открыть боковую панель задачи");
        }
        if (active) {
            if (userAction && active !== previous) active.classList.add("ui-panel-motion", "ui-panel-away");
            syncLayer(active);
            if (active.classList.contains("ui-panel-away")) {
                active.getBoundingClientRect(); // Start the shared transition after entering the grid/top layer.
                active.classList.remove("ui-panel-away");
            }
        }
        if (embedded) {
            window.parent.postMessage({ type: "task-editor-instructions", open: !!active }, window.location.origin);
        }
        if (userAction && wide.matches && (!settings || (active !== settings && previous !== settings))) {
            desktopOpen = Boolean(active);
            try { localStorage.setItem(storageKey, desktopOpen ? "open" : "closed"); } catch (_) { /* Optional. */ }
        }
        if (!userAction) return;
        if (active) {
            active.closest("dialog").scrollTop = 0;
            active.querySelector(".ui-sidebar-close")?.focus();
        } else if (afterClose) {
            afterClose();
        } else if (panels.get(previous)?.getClientRects().length) {
            panels.get(previous).focus();
        } else if (!contextToggle?.hidden) {
            contextToggle?.focus();
        }
    }

    function register(panel, toggle) {
        if (!panel.closest("dialog").id) panel.closest("dialog").id = panel.id + "-layer";
        panels.set(panel, toggle);
        if (toggle && panel !== context) {
            toggle.hidden = false;
            toggle.addEventListener("click", () => {
                if (active === panel) {
                    showPanel(null);
                    return;
                }
                if (panel === settings && tab !== "edit") grid.querySelector('[data-hub-tab-btn="edit"]')?.click();
                showPanel(panel);
            });
        }
        panel.querySelectorAll("[data-methodology-close], [data-type-close], [data-task-context-close]").forEach(button => {
            button.addEventListener("click", () => showPanel(null));
        });
        panel.closest("dialog").addEventListener("cancel", event => {
            event.preventDefault();
            showPanel(null);
        });
    }

    if (sidebar) register(sidebar, grid.querySelector("[data-methodology-toggle]"));
    if (settings) {
        // Keep the original controls, owner and listeners, including validity,
        // FormData and the task's existing dirty-state/optimistic-lock checks.
        const fields = grid.querySelector("[data-inline-social-fields]");
        const form = fields.closest("form");
        fields.querySelectorAll("input, select, textarea, button").forEach(control => {
            control.setAttribute("form", form.id);
        });
        settings.querySelector("[data-type-fields]").append(fields);
        form.dispatchEvent(new Event("task-fields-docked"));
        register(settings, grid.querySelector("[data-type-toggle]"));
        fields.addEventListener("invalid", () => {
            if (active !== settings) showPanel(settings);
        }, true);
        grid.querySelectorAll('[data-hub-tab-btn]:not([data-hub-tab-btn="edit"])').forEach(button => {
            button.addEventListener("click", () => {
                if (active === settings) showPanel(null, false);
            });
        });

    }

    if (context) register(context, contextToggle);
    contextToggle?.addEventListener("click", () => showPanel(active ? null : desiredPanel()));

    function syncTab() {
        const content = tabContent();
        for (const section of contexts) section.hidden = section !== content;
        // Desktop: keep the user's visibility preference across tabs. Narrow
        // touch/modal: never automatically conceal the newly selected pane.
        showPanel(wide.matches && desktopOpen ? desiredPanel() : null, false);
    }
    function jumpTo(id) {
        const target = document.getElementById(id);
        if (!target?.getClientRects().length || !root.contains(target)) return;
        target.setAttribute("tabindex", "-1");
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: "nearest" });
    }
    root.addEventListener("task-editor:tab-change", event => {
        const closeToTab = Boolean(active && !wide.matches && active.contains(document.activeElement));
        const target = event.detail.target;
        tab = event.detail.tab;
        syncTab();
        if (target) jumpTo(target);
        else if (closeToTab) root.querySelector('[data-hub-tab-btn][aria-selected="true"]')?.focus();
    });
    context?.addEventListener("click", event => {
        const link = event.target.closest("[data-task-context-jump]");
        if (!link) return;
        event.preventDefault();
        const target = link.hash.slice(1);
        if (!wide.matches) showPanel(null, true, false, () => jumpTo(target));
        else jumpTo(target);
    });
    const dockJsonEl = root.querySelector("[data-dock-context-data]");
    let taskDockData = null;
    try { taskDockData = dockJsonEl ? JSON.parse(dockJsonEl.textContent) : null; } catch (_) { /* No data. */ }
    const canSendTaskSuggestions = Boolean(
        taskDockData?.task_chat_authorized === true &&
        taskDockData.context_id === "task:" + taskId &&
        taskDockData.boundary === "cloud" &&
        Array.isArray(taskDockData.suggestions) &&
        taskDockData.suggestions.length
    );
    const chatFrame = root.querySelector("[data-hub-agent-frame]");
    const pushSuggestionsToFrame = () => {
        if (!canSendTaskSuggestions || !chatFrame?.hasAttribute("src")) return;
        chatFrame.contentWindow?.postMessage(
            { type: "task-chat:set-suggestions", taskId, suggestions: taskDockData.suggestions },
            location.origin
        );
    };
    if (chatFrame && canSendTaskSuggestions) {
        chatFrame.addEventListener("load", pushSuggestionsToFrame);
        if (chatFrame.contentDocument?.readyState === "complete") pushSuggestionsToFrame();
    }
    const questions = context?.querySelector("[data-task-chat-suggestions]");
    if (questions && canSendTaskSuggestions) {
        questions.dispatchEvent(new CustomEvent("task-chat:questions-mount", {
            bubbles: true,
            detail: {
                suggestions: taskDockData.suggestions,
                onSelect(text) {
                    const frame = root.querySelector("[data-hub-tab-pane]:not([hidden]) [data-hub-agent-frame]");
                    if (!frame?.hasAttribute("src")) return;
                    const send = () => {
                        if (!frame.closest("[data-hub-tab-pane]").hidden) {
                            frame.contentWindow?.postMessage({ type: "task-chat:draft-question", taskId, text }, location.origin);
                        }
                    };
                    const draftQuestion = () => {
                        if (frame.contentDocument?.readyState === "complete") send();
                        else frame.addEventListener("load", send, { once: true });
                    };
                    if (!wide.matches) showPanel(null, true, false, draftQuestion);
                    else draftQuestion();
                },
            },
        }));
    }
    if (context || contextToggle) syncTab();
    else showPanel(sidebar && !embedded && wide.matches && desktopOpen ? sidebar : null, false);

    const nestedDialog = () => document.querySelector("dialog:modal:not(.task-instructions-layer)");
    function resizePanel() {
        if (nestedDialog()) return;
        if (!active) {
            if (wide.matches && desktopOpen && context) syncTab();
            return;
        }
        const focused = document.activeElement;
        syncLayer(active);
        if (active.contains(focused)) focused.focus({ preventScroll: true });
    }
    wide.addEventListener("change", resizePanel);
    document.addEventListener("close", event => {
        if (event.target.matches("dialog:not(.task-instructions-layer)")) resizePanel();
    }, true);
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented || !active || nestedDialog()) return;
        event.preventDefault();

        showPanel(null);
    });
    if (embedded) {
        window.addEventListener("message", event => {
            if (event.origin !== location.origin || event.source !== window.parent) return;
            if (event.data?.type !== "task-editor-hide-instructions") return;
            const child = nestedDialog();
            if (child) child.requestClose?.();
            else showPanel(null);
        });
    }

    if (!sidebar) return;
    sidebar.addEventListener("keydown", event => {
        // Allow the shared model picker to dismiss itself before the task panel.
        if (event.key === "Escape" && event.target.closest("[data-chat-model-picker][open]")) {
            event.preventDefault();
        }
    });
    const scenario = grid.querySelector("[data-scenario-dialog]");
    window.addEventListener("message", event => {
        if (event.origin !== location.origin || !scenario?.open) return;
        if (event.source !== scenario.querySelector("iframe").contentWindow) return;
        if (event.data?.type === "scenario-editor-close") {
            scenario.close();
            scenario.querySelector("iframe").removeAttribute("src");
        }
    });
    sidebar.querySelector("[data-scenario-open]")?.addEventListener("click", event => {
        event.preventDefault();
        const frame = scenario.querySelector("iframe");
        if (!frame.hasAttribute("src")) {
            const url = new URL(event.currentTarget.href);
            url.searchParams.set("embedded", "1");
            frame.src = url.href;
        }
        scenario.showModal();
    });

    const history = sidebar.querySelector("[data-revision-switcher]");
    const comparison = grid.querySelector("[data-revision-dialog]");
    history.querySelectorAll("[data-revision-compare]").forEach(button => {
        button.addEventListener("click", () => {
            const template = button.parentElement.querySelector("[data-revision-content]");
            comparison.querySelector("#task-diff-title").textContent = button.dataset.comparisonTitle;
            comparison.querySelector("[data-diff-content]").replaceChildren(template.content.cloneNode(true));
            comparison.showModal();
        });
    });
    history.querySelectorAll("[data-rollback-btn]").forEach(button => {
        button.addEventListener("click", () => {
            // The confirmation owns focus; leave the trigger available on cancel.
            document.querySelector("#ui-confirm")?.addEventListener("close", () => {
                history.open = false;
                history.querySelector("summary").focus();
            }, { once: true });
        });
    });

    // A personal list preference only. Never remove append-only run evidence.
    const hideForms = [...history.querySelectorAll("[data-hide-version]")];
    const reveal = history.querySelector("[data-revision-reveal]");
    const pref = "task_hidden_versions:" + history.dataset.historyScope;
    const hidden = new Set();
    try {
        const saved = JSON.parse(localStorage.getItem(pref) || "[]");
        if (Array.isArray(saved)) saved.forEach(id => hidden.add(id));
    } catch (_) { /* Allow session-only hiding when storage is disabled. */ }
    function syncHistory(save) {
        let count = 0;
        for (const form of hideForms) {
            const item = form.closest("[data-revision-item]");
            item.hidden = hidden.has(item.dataset.revisionItem);
            if (item.hidden) count++;
        }
        reveal.hidden = !count;
        reveal.textContent = "Вернуть скрытые версии (" + count + ")";
        if (!save) return;
        try {
            localStorage.setItem(pref, JSON.stringify([...hidden].slice(-50)));
        } catch (_) { /* Session only. */ }
        history.querySelector("summary").focus();
    }
    for (const form of hideForms) {
        form.addEventListener("submit", event => {
            event.preventDefault();
            hidden.add(form.closest("[data-revision-item]").dataset.revisionItem);
            syncHistory(true);
        });
    }
    reveal.addEventListener("click", () => {
        hidden.clear();
        syncHistory(true);
    });
    syncHistory(false);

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
