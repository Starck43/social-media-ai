(() => {
    const dialog = document.querySelector("[data-unified-editor-dialog]");
    const frame = dialog ? dialog.querySelector("iframe") : null;
    const heading = dialog ? dialog.querySelector("#task-dialog-heading") : null;
    const returnManualBtn = dialog ? dialog.querySelector("[data-dialog-return-manual]") : null;
    let returnManualHref = "";
    let opener;

    function setReturnManual(href) {
        returnManualHref = typeof href === "string" ? href : "";
        if (returnManualBtn) {
            returnManualBtn.hidden = !returnManualHref;
        }
    }

    if (window.self !== window.top && document.body) {
        document.body.dataset.embedded = "1";
        document.querySelectorAll("[data-embedded-field]").forEach((el) => {
            el.value = "1";
        });
    }

    function selectHubTab(root, tabName) {
        if (!root || !tabName) return;
        const buttons = root.querySelectorAll("[data-hub-tab-btn]");
        const panes = root.querySelectorAll("[data-hub-tab-pane]");
        let matched = false;
        buttons.forEach((btn) => {
            const active = btn.getAttribute("data-hub-tab-btn") === tabName;
            btn.setAttribute("aria-selected", active ? "true" : "false");
            if (active) matched = true;
        });
        if (!matched) return;
        panes.forEach((pane) => {
            const active = pane.getAttribute("data-hub-tab-pane") === tabName;
            pane.hidden = !active;
            if (active && tabName === "agent") {
                const agentFrame = pane.querySelector("[data-hub-agent-frame]");
                if (agentFrame && !agentFrame.getAttribute("src") && agentFrame.dataset.src) {
                    agentFrame.setAttribute("src", agentFrame.dataset.src);
                }
            }
        });
    }

    const drawerRoot = document.querySelector("[data-task-drawer-root]");
    if (drawerRoot) {
        const params = new URLSearchParams(window.location.search);
        const hash = window.location.hash;
        if (params.get("tab") === "agent" || hash === "#task-chat") {
            selectHubTab(drawerRoot, "agent");
        } else if (params.get("tab") === "manage") {
            selectHubTab(drawerRoot, "manage");
        } else if (params.get("edit") === "1" || hash === "#task-editor-summary") {
            selectHubTab(drawerRoot, "edit");
        }
    }

    function formatIsoDate(offsetDays) {
        const d = new Date();
        d.setDate(d.getDate() + offsetDays);
        const y = d.getFullYear();
        const m = String(d.getMonth() + 1).padStart(2, "0");
        const day = String(d.getDate()).padStart(2, "0");
        return `${y}-${m}-${day}`;
    }

    function openEditorUrl(href, titleText, triggerEl) {
        if (!dialog || typeof dialog.showModal !== "function" || !frame) {
            window.location.assign(href);
            return;
        }
        const calendarModal = document.querySelector("[data-calendar-task-dialog][open]");
        if (calendarModal && typeof calendarModal.close === "function") {
            calendarModal.close();
        }
        opener = triggerEl || document.activeElement;
        setReturnManual("");
        if (heading) {
            heading.textContent = titleText || "Управление задачей";
        }
        const url = new URL(href, window.location.origin);
        url.searchParams.set("embedded", "1");
        frame.src = url.href;
        dialog.showModal();
    }

    function toggleTaskRow(row, forceState) {
        if (!row) return;
        const details = row.querySelector("[data-task-row-details]");
        const toggleBtn = row.querySelector("[data-task-row-toggle]");
        if (!details) return;
        const nextExpanded = typeof forceState === "boolean" ? forceState : details.hidden;
        details.hidden = !nextExpanded;
        row.dataset.expanded = nextExpanded ? "true" : "false";
        if (toggleBtn) {
            toggleBtn.setAttribute("aria-expanded", nextExpanded ? "true" : "false");
        }
    }

    document.addEventListener("click", (event) => {
        const tabBtn = event.target.closest("[data-hub-tab-btn]");
        if (tabBtn) {
            event.preventDefault();
            selectHubTab(
                tabBtn.closest("[data-task-drawer-root]"),
                tabBtn.getAttribute("data-hub-tab-btn")
            );
            return;
        }

        const tabSwitch = event.target.closest("[data-hub-tab-switch]");
        if (tabSwitch) {
            event.preventDefault();
            selectHubTab(
                tabSwitch.closest("[data-task-drawer-root]"),
                tabSwitch.getAttribute("data-hub-tab-switch")
            );
            return;
        }

        const quickDateBtn = event.target.closest("[data-quick-date]");
        if (quickDateBtn) {
            event.preventDefault();
            const mode = quickDateBtn.getAttribute("data-quick-date");
            const form = quickDateBtn.closest("form");
            const dateInput = form ? form.querySelector('input[name="due_date"]') : null;
            const timeInput = form ? form.querySelector('input[name="due_time"]') : null;
            if (dateInput) {
                if (mode === "today") {
                    dateInput.value = formatIsoDate(0);
                } else if (mode === "tomorrow") {
                    dateInput.value = formatIsoDate(1);
                } else if (mode === "clear") {
                    dateInput.value = "";
                    if (timeInput) timeInput.value = "";
                }
                dateInput.dispatchEvent(new Event("input", { bubbles: true }));
            }
            return;
        }

        const cancelBtn = event.target.closest("[data-drawer-cancel]");
        if (cancelBtn && window.self !== window.top) {
            try {
                const parentDialog = window.parent?.document?.querySelector("[data-unified-editor-dialog]");
                if (parentDialog && typeof parentDialog.close === "function") {
                    event.preventDefault();
                    parentDialog.close();
                    return;
                }
            } catch (_) {}
        }

        const quickOption = event.target.closest("[data-task-quick-cmd]");
        if (quickOption) {
            const cmd = quickOption.getAttribute("data-task-quick-cmd");
            const row = quickOption.closest("[data-task-row]");
            if (cmd === "edit") {
                const editHref = quickOption.getAttribute("data-task-edit-href");
                const editTitle = quickOption.getAttribute("data-task-edit-title");
                if (editHref) {
                    openEditorUrl(editHref, editTitle, quickOption);
                }
                return;
            }
            if (row && cmd) {
                const form = row.querySelector("[data-task-quick-form]");
                const opInput = form ? form.querySelector('input[name="operation"]') : null;
                if (form && opInput) {
                    opInput.value = cmd;
                    if (typeof form.requestSubmit === "function") {
                        form.requestSubmit();
                    } else {
                        form.submit();
                    }
                }
            }
            return;
        }

        const toggleBtn = event.target.closest("[data-task-row-toggle]");
        if (toggleBtn) {
            event.preventDefault();
            toggleTaskRow(toggleBtn.closest("[data-task-row]"));
            return;
        }

        const link = event.target.closest("a[data-unified-task-editor]");
        if (link) {
            if (
                event.defaultPrevented ||
                event.button !== 0 ||
                event.ctrlKey ||
                event.metaKey ||
                event.shiftKey ||
                event.altKey
            ) {
                return;
            }
            event.preventDefault();
            openEditorUrl(
                link.href,
                link.getAttribute("data-unified-task-title") || link.textContent.trim(),
                link
            );
            return;
        }

        const row = event.target.closest("[data-task-row]");
        if (
            row &&
            !event.target.closest(
                "a, button, form, input, select, textarea, label, [data-shell-popover], [role='listbox']"
            )
        ) {
            const selection = window.getSelection ? String(window.getSelection()) : "";
            if (!selection) {
                toggleTaskRow(row);
            }
        }
    });

    if (dialog && frame) {
        if (returnManualBtn) {
            returnManualBtn.addEventListener("click", () => {
                if (!returnManualHref) return;
                const url = new URL(returnManualHref, window.location.origin);
                url.searchParams.set("embedded", "1");
                setReturnManual("");
                frame.src = url.href;
            });
        }

        window.addEventListener("message", (event) => {
            if (event.origin !== window.location.origin || !dialog.open || event.source !== frame.contentWindow) {
                return;
            }
            if (event.data?.type === "task-editor-mode") {
                if (event.data.mode === "agent" && event.data.manualHref) {
                    setReturnManual(event.data.manualHref);
                } else {
                    setReturnManual("");
                }
            }
        });

        frame.addEventListener("load", () => {
            if (!dialog.open) return;
            try {
                if (frame.contentDocument?.body) {
                    frame.contentDocument.body.dataset.embedded = "1";
                }
            } catch (_) {}
            let url;
            try { url = new URL(frame.contentWindow.location.href); }
            catch (_) { return; }
            if (
                url.origin === window.location.origin &&
                url.searchParams.get("embedded") !== "1"
            ) {
                window.location.assign(url.href);
            }
        });

        dialog.addEventListener("close", () => {
            setReturnManual("");
            frame.removeAttribute("src");
            opener?.focus();
        });
    }
})();
