(() => {
    const dialog = document.querySelector("[data-unified-editor-dialog]");
    const frame = dialog ? dialog.querySelector("iframe") : null;
    const heading = dialog ? dialog.querySelector("#task-dialog-heading") : null;
    let opener;

    function openEditorUrl(href, titleText, triggerEl) {
        if (!dialog || typeof dialog.showModal !== "function" || !frame) {
            window.location.assign(href);
            return;
        }
        opener = triggerEl || document.activeElement;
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
            frame.removeAttribute("src");
            opener?.focus();
        });
    }
})();
