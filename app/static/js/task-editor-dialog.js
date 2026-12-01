(() => {
    const dialog = document.querySelector("[data-unified-editor-dialog]");
    if (!dialog || typeof dialog.showModal !== "function") return;
    const frame = dialog.querySelector("iframe");
    const heading = dialog.querySelector("#task-dialog-heading");
    let opener;

    document.addEventListener("click", (event) => {
        const link = event.target.closest("a[data-unified-task-editor]");
        if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
            event.shiftKey || event.altKey) return;
        event.preventDefault();
        opener = link;
        if (heading) {
            heading.textContent = link.getAttribute("data-unified-task-title") || link.textContent.trim() || "Управление задачей";
        }
        const url = new URL(link.href);
        url.searchParams.set("embedded", "1");
        frame.src = url.href;
        dialog.showModal();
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
            url.searchParams.get("embedded") !== "1" &&
            /^\/(?:web\/|app\/)?tasks\/(?:items\/)?\d+$/.test(url.pathname)
        ) {
            window.location.assign(url.href);
        }
    });
    dialog.addEventListener("close", () => {
        frame.removeAttribute("src");
        opener?.focus();
    });
})();
