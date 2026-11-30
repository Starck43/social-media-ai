(() => {
    const dialog = document.querySelector("[data-unified-editor-dialog]");
    if (!dialog || typeof dialog.showModal !== "function") return;
    const frame = dialog.querySelector("iframe");
    let opener;

    document.addEventListener("click", (event) => {
        const link = event.target.closest("a[data-unified-task-editor]");
        if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
            event.shiftKey || event.altKey) return;
        event.preventDefault();
        opener = link;
        const url = new URL(link.href);
        url.searchParams.set("embedded", "1");
        frame.src = url.href;
        dialog.showModal();
    });
    frame.addEventListener("load", () => {
        if (!dialog.open) return;
        const url = new URL(frame.contentWindow.location.href);
        if (url.origin === window.location.origin && /^\/app\/task-hub\/items\/\d+$/.test(url.pathname)) {
            window.location.assign(url.href);
        }
    });
    dialog.addEventListener("close", () => {
        frame.removeAttribute("src");
        opener?.focus();
    });
})();
