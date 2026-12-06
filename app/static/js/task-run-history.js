(() => {
    "use strict";
    function watch(root) {
        if (root.dataset.watching) return;
        root.dataset.watching = "1";
        let timer;
        async function refresh() {
            if (!root.isConnected) return;
            if (!document.hidden) {
                try {
                    const response = await fetch(root.dataset.taskRunHistory, {
                        credentials: "same-origin", headers: {"Accept": "text/html"}
                    });
                    if (!response.ok || response.redirected) return;
                    const fragment = document.createElement("template");
                    fragment.innerHTML = await response.text();
                    if (!root.isConnected || !fragment.content.querySelector("#task-results-card")) return;
                    root.replaceChildren(fragment.content);
                } catch (_) { /* Keep the last confirmed state and retry. */ }
            }
            if (root.querySelector('[data-live="true"]')) timer = setTimeout(refresh, 5000);
        }
        if (root.querySelector('[data-live="true"]')) timer = setTimeout(refresh, 5000);
        window.addEventListener("pagehide", () => clearTimeout(timer), {once: true});
    }
    function init() { document.querySelectorAll("[data-task-run-history]").forEach(watch); }
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
    new MutationObserver(init).observe(document.documentElement, {childList: true, subtree: true});
})();
