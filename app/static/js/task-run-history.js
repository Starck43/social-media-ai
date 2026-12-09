(() => {
    "use strict";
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
        if (root.querySelector('[data-live="true"]')) timer = setTimeout(refresh, 5000);
        window.addEventListener("pagehide", () => clearTimeout(timer), {once: true});
    }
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
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
    new MutationObserver(init).observe(document.documentElement, {childList: true, subtree: true});
})();
