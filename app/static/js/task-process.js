(() => {
    const panel = document.querySelector("[data-task-process]");
    if (!panel) return;
    const body = panel.querySelector("[data-process-body]");
    let pending;
    panel.addEventListener("toggle", async () => {
        pending?.abort();
        body.replaceChildren();
        if (!panel.open) return;
        const controller = pending = new AbortController();
        body.textContent = "Загружаем связанные задачи…";
        try {
            const response = await fetch(panel.dataset.taskProcess, {
                signal: controller.signal, cache: "no-store", redirect: "error",
            });
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (!controller.signal.aborted) body.innerHTML = html;
        } catch {
            if (!controller.signal.aborted) body.textContent = "Связанные задачи недоступны. Откройте раздел ещё раз.";
        }
    });
    panel.addEventListener("keydown", event => {
        if (!event.target.matches("[data-process-link]") || event.altKey || event.metaKey || event.ctrlKey) return;
        const links = Array.from(panel.querySelectorAll("[data-process-link]"));
        const index = links.indexOf(event.target);
        const target = {
            ArrowRight: index + 1, ArrowDown: index + 1,
            ArrowLeft: index - 1, ArrowUp: index - 1,
            Home: 0, End: links.length - 1,
        }[event.key];
        if (links[target]) {
            event.preventDefault();
            links[target].focus();
        }
    });
})();
