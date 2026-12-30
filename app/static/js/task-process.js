(() => {
    const panel = document.querySelector("[data-task-process]");
    if (!panel) return;
    const body = panel.querySelector("[data-process-body]");
    let pending;
    const params = new URLSearchParams(location.search);
    let saving = false;
    async function load(edit = false, before = "") {
        pending?.abort();
        body.replaceChildren();
        if (!panel.open) return;
        const url = new URL(panel.dataset.taskProcess, location.href);
        if (edit) url.searchParams.set("edit", "1");
        if (before) url.searchParams.set("before", before);
        const controller = pending = new AbortController();
        body.textContent = "Загружаем связанные задачи…";
        try {
            const response = await fetch(url, {
                signal: controller.signal, cache: "no-store", redirect: "error",
            });
            if (!response.ok) throw new Error();
            const html = await response.text();
            if (controller.signal.aborted) return;
            body.innerHTML = html;
            body.dispatchEvent(new CustomEvent("shell:popover-mount", { bubbles: true }));
            if (edit) body.querySelector("[data-process-heading]")?.focus();
        } catch {
            if (!controller.signal.aborted) body.textContent = "Связанные задачи недоступны. Откройте раздел ещё раз.";
        }
    }
    panel.addEventListener("toggle", () => load());
    if (params.get("process") === "1") {
        panel.open = true;
        panel.querySelector("summary").focus();
    }
    body.addEventListener("click", event => {
        const button = event.target.closest("[data-process-view], [data-process-edit]");
        if (!button || saving) return;
        const edit = button.hasAttribute("data-process-edit");
        if (!edit) panel.querySelector("summary").focus();
        load(edit, button.dataset.processEdit);
    });
    body.addEventListener("change", event => {
        if (event.target.name !== "predecessor") return;
        event.target.form.querySelector('[value="add"]').disabled = !event.target.value;
    });
    body.addEventListener("submit", async event => {
        const form = event.target;
        if (!form.matches("[data-process-change]")) return;
        event.preventDefault();
        if (saving || !event.submitter) return;
        const error = body.querySelector("[data-process-error]");
        const data = new FormData(form, event.submitter);
        saving = true;
        event.submitter.disabled = true;
        error.hidden = true;
        try {
            if (document.querySelector("[data-track-dirty] [data-task-save]:enabled, [data-retry-draft]")) {
                const agreed = await window.uiConfirm?.({
                    title: "Обновить карточку после сохранения?",
                    message: "Несохранённые правки в карточке задачи будут потеряны.",
                    label: "Сохранить связь и обновить",
                });
                if (!agreed) return;
            }
            const response = await fetch(form.action, {method: "POST", body: data, redirect: "error"});
            const result = await response.json();
            if (response.ok && result.saved) {
                const url = new URL(location.pathname, location.origin);
                if (params.get("embedded") === "1") url.searchParams.set("embedded", "1");
                url.searchParams.set("tab", "manage");
                url.searchParams.set("process", "1");
                url.searchParams.set("saved", "1");
                location.assign(url);
                return;
            }
            error.textContent = result.error || "Нет доступа к изменению этой связи.";
        } catch {
            error.textContent = "Не удалось проверить сохранение. Обновите схему.";
        } finally {
            saving = false;
            event.submitter.disabled = false;
        }
        error.hidden = false;
        error.nextElementSibling.hidden = false;
        error.focus();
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
