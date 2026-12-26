(() => {
    "use strict";
    function syncHistoryToggle(root) {
        const expanded = root.dataset.historyExpanded === "1";
        root.querySelectorAll("[data-run-history-extra]").forEach((item) => {
            item.hidden = !expanded;
        });
        const button = root.querySelector("[data-run-history-toggle]");
        if (button) {
            const count = button.dataset.hiddenCount || String(root.querySelectorAll("[data-run-history-extra]").length);
            button.setAttribute("aria-expanded", expanded ? "true" : "false");
            button.textContent = expanded ? "Скрыть остальные запуски" : `Показать остальные запуски (${count})`;
        }
    }
    function watch(root) {
        if (root.dataset.watching) return;
        root.dataset.watching = "1";
        let timer;
        let refreshing = false;
        async function refresh() {
            if (refreshing || !root.isConnected) return;
            refreshing = true;
            if (timer) { clearTimeout(timer); timer = null; }
            try {
                if (!document.hidden) {
                    const response = await fetch(root.dataset.taskRunHistory, {
                        credentials: "same-origin", headers: {"Accept": "text/html"}
                    });
                    if (response.ok && !response.redirected) {
                        const fragment = document.createElement("template");
                        fragment.innerHTML = await response.text();
                        if (root.isConnected && fragment.content.querySelector("#task-results-card")) {
                            root.replaceChildren(fragment.content);
                            syncHistoryToggle(root);
                        }
                    }
                }
            } catch (_) { /* Keep the last confirmed state and retry. */ }
            finally {
                refreshing = false;
            }
            if (root.isConnected && root.querySelector('[data-live="true"]')) timer = setTimeout(refresh, 5000);
        }
        // A run launched from this page (modal) must arm the watcher even
        // though the stale DOM has no live run yet: the first refresh picks
        // up the admitted pending run and polling continues while it lives.
        root._historyRefresh = () => { void refresh(); };
        syncHistoryToggle(root);
        if (root.querySelector('[data-live="true"]')) timer = setTimeout(refresh, 5000);
        window.addEventListener("pagehide", () => clearTimeout(timer), {once: true});
    }
    document.addEventListener("submit", async (event) => {
        const form = event.target.closest("form[data-task-run-cancel-form]");
        if (!form || event.defaultPrevented) return;
        event.preventDefault();
        const root = form.closest("[data-task-run-history]");
        const button = form.querySelector("button[type='submit']");
        const originalText = button ? button.textContent : "";
        if (button) {
            button.disabled = true;
            button.textContent = "Прерываем…";
        }
        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
                credentials: "same-origin",
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data || data.ok !== true) {
                throw new Error("cancel_failed");
            }
            if (root && root._historyRefresh) root._historyRefresh();
            const taskId = form.dataset.taskId;
            const runId = form.dataset.runId;
            if (taskId && runId) {
                window.dispatchEvent(new CustomEvent("task-run-cancelled", {
                    detail: {
                        taskId,
                        runId,
                        taskUrl: `/web/tasks/${taskId}`,
                        statusUrl: `/web/tasks/${taskId}/runs/${runId}/status`,
                    },
                }));
            }
            if (window.self !== window.top) {
                window.parent.postMessage({ type: "task-editor-saved" }, window.location.origin);
            }
        } catch (_) {
            if (button) {
                button.disabled = false;
                button.textContent = originalText || "Прервать работу";
            }
        }
    });

    document.addEventListener("click", (event) => {
        const resultLink = event.target.closest("a[data-task-run-view-result]");
        if (resultLink) {
            if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
            const resultsTab = document.querySelector('[data-hub-tab-btn="results"]');
            const panel = document.querySelector("[data-task-results-panel]");
            if (resultsTab && panel) {
                event.preventDefault();
                const runId = resultLink.dataset.taskRunViewResult || "";
                resultsTab.click();
                panel.dispatchEvent(new CustomEvent("task-results:load", {
                    bubbles: true,
                    detail: { runId },
                }));
            }
            return;
        }
        const toggle = event.target.closest("[data-run-history-toggle]");
        if (!toggle) return;
        const root = toggle.closest("[data-task-run-history]");
        if (!root) return;
        event.preventDefault();
        root.dataset.historyExpanded = root.dataset.historyExpanded === "1" ? "0" : "1";
        syncHistoryToggle(root);
    });
    function init() { document.querySelectorAll("[data-task-run-history]").forEach(watch); }
    window.addEventListener("task-run-admitted", (event) => {
        const taskUrl = event.detail && event.detail.taskUrl;
        if (!taskUrl) return;
        document.querySelectorAll("[data-task-run-history]").forEach((root) => {
            if (root.dataset.taskRunHistory === taskUrl + "/run-history" && root._historyRefresh) {
                root._historyRefresh();
            }
        });
    });
    window.addEventListener("task-run-cancelled", (event) => {
        const taskUrl = event.detail && event.detail.taskUrl;
        if (!taskUrl) return;
        document.querySelectorAll("[data-task-run-history]").forEach((root) => {
            if (root.dataset.taskRunHistory === taskUrl + "/run-history" && root._historyRefresh) {
                root._historyRefresh();
            }
        });
    });
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
    new MutationObserver(init).observe(document.documentElement, {childList: true, subtree: true});
})();
