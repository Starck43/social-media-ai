// Task membership is a draft. Only the editor submit publishes these keys.
(() => {
    const panel = document.querySelector("[data-folder-panel]");
    if (!panel) return;
    const form = panel.querySelector("[name=disk_limit]").form;
    const selected = panel.querySelector("[data-disk-selected]");
    const available = panel.querySelector("[data-disk-list]");
    const status = panel.querySelector("[data-disk-status]");
    const refresh = panel.querySelector("[data-refresh-disks]");
    const inputs = () => [...panel.querySelectorAll('[name="disk_key"]')];
    const applicable = () => !panel.querySelector("[name=disk_limit]").disabled;
    let generation = 0;

    const draftButton = form.querySelector("[data-folder-draft]");
    function showMembership(input) {
        const container = input.checked ? selected : available;
        if (input.parentElement.parentElement !== container) container.append(input.parentElement);
        if (draftButton) draftButton.hidden = !!selected.childElementCount;
        panel.querySelector("[data-disk-empty]").hidden = !!selected.childElementCount;
    }
    inputs().forEach(showMembership);
    form.addEventListener("change", event => {
        if (["task_type", "crm_entity_kind", "crm_scenario_id", "crm_destination", "crm_dry_run", "crm_deal_files"]
            .includes(event.target.name)) generation++;
    });

    async function choose(input) {
        const connectionId = input.dataset.connection;
        const snapshot = generation;
        const draft = panel.querySelector("[name=disk_draft]");
        let view;
        async function send({action, signal, choices = [], choice = "", offset = 0}) {
            const response = await fetch("/web/tasks/folders/" + connectionId + "/select", {
                method: "POST", redirect: "error", mode: "same-origin", signal,
                body: new URLSearchParams({
                    _csrf: form.elements.namedItem("_csrf").value, task_id: panel.dataset.task,
                    draft: view?.draft || draft.value, key: input.value, action, access: "list", scope: view?.scope || "",
                    browser: view?.csrf || "", choices: JSON.stringify(choices), choice, offset,
                }),
            });
            if (!response.ok) throw new Error("folder_unavailable");
            return response.json();
        }
        const refs = await window.FolderSelection.open({
            launcher: input, provider: "yandex_disk", connectionId, access: "list",
            cloudCaller: {
                async open({signal}) { view = await send({action: "open", signal}); return view; },
                act: send,
            },
        });
        if (refs?.length && snapshot === generation && applicable() && panel.contains(input)) {
            draft.value = view.draft;
            input.checked = true;
            input.dispatchEvent(new Event("change", {bubbles: true}));
        }
    }

    panel.addEventListener("click", event => {
        const input = event.target;
        if (input.name !== "disk_key" || !input.checked) return;
        if (selected.childElementCount >= 8) {
            event.preventDefault();
            status.textContent = "Можно выбрать до восьми папок.";
        } else if (input.dataset.provider === "yandex_disk") {
            event.preventDefault();
            choose(input).catch(() => { status.textContent = "Обновите список и проверьте подключение."; });
        }
    });
    panel.addEventListener("change", event => {
        if (event.target.name !== "disk_key") return;
        showMembership(event.target);
        event.target.focus({preventScroll: true});
        status.textContent = "Выбрано папок: " + selected.childElementCount;
    });

    async function reload() {
        if (!applicable()) return;
        const snapshot = ++generation;
        try {
            const response = await fetch("/web/tasks/eligible-sources?task_kind=documents", {
                cache: "no-store", redirect: "error", mode: "same-origin",
            });
            if (!response.ok) throw new Error();
            const {sources, truncated} = await response.json();
            if (snapshot !== generation || !applicable()) return;
            const keys = new Set(inputs().filter(input => input.checked).map(input => input.value));
            const rows = [];
            for (const source of sources) {
                if (keys.delete(source.disk_key)) continue;
                const row = panel.querySelector("[data-disk-row]").content.firstElementChild.cloneNode(true);
                const input = row.querySelector("input");
                input.value = source.disk_key;
                input.dataset.provider = source.provider;
                if (source.provider === "google_drive" && form.elements.task_type.value !== "documents") {
                    input.disabled = true;
                    row.hidden = true;
                }
                input.dataset.connection = source.binding.resource_id;
                if (form.id) input.setAttribute("form", form.id);
                row.querySelector(".task-editor-source-name").textContent = source.disk_name;
                rows.push(row);
            }
            available.replaceChildren(...rows);
            status.textContent = keys.size ? "Источник недоступен. Переподключите диск или снимите отметку." :
                !sources.length ? "Нет доступных папок. Проверьте подключение." :
                truncated ? "Показана часть подключений." : "";
        } catch {
            if (snapshot === generation) status.textContent = "Не удалось обновить список. Попробуйте ещё раз.";
        }
    }
    refresh.addEventListener("click", reload);
    document.getElementById("source-connect-dialog")?.addEventListener("close", reload);
})();
