(() => {
    "use strict";
    const panel = document.querySelector("[data-task-event]");
    if (!panel) return;
    const find = selector => panel.querySelector(selector);
    const form = find("[data-event-form]");
    const status = find("[data-event-status]");
    const review = find("[data-event-review]");
    const preview = find("[data-event-preview]");
    const confirm = find("[data-event-confirm]");
    const remove = find("[data-event-delete]");
    const title = form.elements.title;
    const cancel = find("[data-event-cancel]");
    const connections = find("[data-event-connections]");
    const choices = find("[data-event-destinations]");
    const unconfirmed = "Результат не подтверждён. Проверьте календарь. Повторной отправки не будет.";
    const reviewHeading = find("#event-review-heading");
    const summary = find("[data-event-summary]");
    const outcomes = {
        create: "Событие добавлено в календарь.",
        update: "Событие в календаре изменено.",
        delete: "Событие удалено из календаря.",
    };
    let pending, approved, readRequest, editable, refreshQueued;

    function editTarget(target) {
        editable = target;
        find("[data-event-create-target]").hidden = Boolean(target);
        find("[data-event-create-target]").disabled = Boolean(target);
        find("[data-event-create-note]").hidden = Boolean(target);
        find("[data-event-edit-target]").hidden = !target;
        find("[data-event-edit-title]").hidden = !target;
        title.disabled = !target;
        title.required = Boolean(target);
        remove.hidden = !target;
        if (!target) return;
        title.value = target.title;
        for (const name of ["start", "end", "timezone"]) form.elements[name].value = target[name];
        find("[data-event-edit-target]").textContent = target.destination;
        preview.textContent = "Проверить изменения";
    }

    function resume() {
        pending = false;
        if (!refreshQueued) return;
        refreshQueued = false;
        refresh();
    }

    function describeTime(event) {
        return event.start + " – " + event.end + " · " + event.timezone;
    }

    async function post(operation, body, signal) {
        const response = await fetch(form.action.replace(/preview$/, operation), {
            method: "POST", body, signal, credentials: "same-origin", mode: "same-origin",
            cache: "no-store", redirect: "error",
        });
        const result = await response.json();
        if (!response.ok) {
            const message = typeof result.detail === "string" && /[А-Яа-я]/.test(result.detail) ? result.detail : "";
            throw {messageForUser: message};
        }
        return result;
    }

    function edit() {
        approved = null;
        review.hidden = true;
        form.hidden = false;
    }

    function finish(text) {
        approved = null;
        form.hidden = review.hidden = true;
        status.textContent = text;
        cancel.textContent = "Закрыть";
        status.focus();
    }

    async function refresh() {
        if (!panel.open) return;
        if (pending) {
            refreshQueued = true;
            return;
        }
        pending = true;
        preview.disabled = true;
        approved = null;
        review.hidden = true;
        remove.disabled = true;
        readRequest = new AbortController();
        status.textContent = "Проверяем календари…";
        const body = new FormData();
        for (const name of ["_csrf", "context", "expected_version"]) body.set(name, form.elements[name].value);
        try {
            const result = await post("destinations", body, readRequest.signal);
            if (!panel.open || readRequest.signal.aborted) return;
            find("[data-event-reauth]").hidden = !result.reauth;
            if (result.reauth) {
                finish("Нужно снова войти в Яндекс Календарь.");
                return;
            }
            summary.textContent = result.linked ? "Событие в календаре" : "Добавить в календарь";
            if (result.linked === "synced" && result.editable && !result.disabled) {
                editTarget(result.editable);
                connections.hidden = true;
                edit();
                status.textContent = "";
                preview.disabled = remove.disabled = false;
                cancel.textContent = "Отмена";
                return;
            }
            if (result.linked) {
                finish(result.linked === "deleted" ? "Событие удалено из календаря." : result.linked === "synced" ? "Событие уже добавлено." : unconfirmed);
                return;
            }
            if (result.disabled) {
                finish("Запись в календарь выключена. Задача сохранена.");
                return;
            }
            if (editable) {
                for (const name of ["title", "start", "end", "timezone"]) {
                    form.elements[name].value = form.elements[name].defaultValue;
                }
            }
            editTarget(null);
            preview.textContent = "Проверить событие";
            const selected = choices.querySelector("input:checked")?.value;
            choices.replaceChildren();
            for (const item of result.choices) {
                const option = find("[data-event-choice]").content.cloneNode(true);
                const radio = option.querySelector("input");
                radio.value = String(item.id);
                radio.checked = selected === radio.value;
                option.querySelector("[data-event-label]").textContent = item.label;
                choices.append(option);
            }
            edit();
            for (const button of connections.querySelectorAll("[data-source-connect]")) {
                button.hidden = !result.connectors.includes(button.dataset.sourceConnect);
            }
            connections.hidden = !result.connectors.length;
            status.textContent = result.choices.length ? "" : connections.hidden
                ? "Нет доступных календарей с правом записи." : "Подключите календарь с правом записи.";
            if (!result.choices.length) connections.open = true;
            preview.disabled = !result.choices.length;
            cancel.textContent = "Отмена";
        } catch (error) {
            if (!readRequest.signal.aborted) {
                finish(error.messageForUser || "Не удалось получить список календарей. Задача сохранена.");
            }
        } finally {
            readRequest = null;
            resume();
        }
    }

    function abandonPreview() {
        approved = null;
        readRequest?.abort();
        form.hidden = review.hidden = true;
    }

    panel.addEventListener("toggle", () => {
        if (panel.open) refresh();
        else abandonPreview();
    });
    document.getElementById("source-connect-dialog")?.addEventListener("close", refresh);
    cancel.addEventListener("click", () => {
        abandonPreview();
        preview.disabled = true;
        panel.open = false;
        find("summary").focus();
    });
    find("[data-event-back]").addEventListener("click", () => {
        const backTo = approved?.get("change") === "delete" ? remove : preview;
        edit();
        backTo.focus();
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        showPreview(editable ? "update" : "create");
    });
    remove.addEventListener("click", () => {
        if (editable) showPreview("delete");
    });

    async function showPreview(change) {
        if (pending || preview.disabled || !panel.open) return;
        pending = true;
        preview.disabled = remove.disabled = true;
        const body = new FormData(form);
        if (editable) {
            body.set("change", change);
            body.set("event_id", editable.event_id);
            body.set("connection_id", editable.connection_id);
        }
        if (change === "delete") {
            for (const name of ["title", "start", "end", "timezone"]) body.delete(name);
        }
        readRequest = new AbortController();
        status.textContent = "Проверяем событие…";
        try {
            const result = await post("preview", body, readRequest.signal);
            if (!panel.open || readRequest.signal.aborted) return;
            const editing = change !== "create";
            if (!result.confirmation || (editing && (result.change !== change || !result.before))) {
                throw new Error("Invalid event preview");
            }
            const deleting = change === "delete";
            status.textContent = "";
            reviewHeading.textContent = deleting ? "Какое событие будет удалено" :
                editing ? "Проверка изменений" : "Что получит календарь";
            find("[data-event-to]").textContent = result.destination;
            find("[data-event-before]").hidden = !editing;
            if (editing) {
                find("[data-event-before-title]").textContent = result.before.title;
                find("[data-event-before-time]").textContent = describeTime(result.before);
            }
            find("[data-event-after-label]").hidden = change !== "update";
            find("[data-event-title]").hidden = find("[data-event-time]").hidden = deleting;
            if (!deleting) {
                find("[data-event-title]").textContent = result.title;
                find("[data-event-time]").textContent = describeTime(result);
            }
            find("[data-event-review-note]").hidden = editing;
            confirm.textContent = deleting ? "Удалить событие" :
                editing ? "Подтвердить изменения" : "Подтвердить отправку";
            confirm.classList.toggle("ui-button-danger-quiet", deleting);
            confirm.classList.toggle("ui-button-soft", !deleting);
            find("[data-event-back]").textContent = deleting ? "Назад" : "Изменить";
            body.set("confirmation", result.confirmation);
            approved = body;
            form.hidden = true;
            review.hidden = false;
            reviewHeading.focus();
        } catch (error) {
            if (!readRequest.signal.aborted) {
                status.textContent = error.messageForUser || "Проверка недоступна. Задача сохранена.";
            }
        } finally {
            readRequest = null;
            preview.disabled = remove.disabled = false;
            resume();
        }
    }

    confirm.addEventListener("click", async () => {
        if (pending || !approved) return;
        pending = true;
        const body = approved;
        const change = body.get("change") || "create";
        try {
            if (change === "delete") {
                const target = find("[data-event-to]").textContent;
                const name = find("[data-event-before-title]").textContent;
                const time = find("[data-event-before-time]").textContent;
                const accepted = await globalThis.uiConfirm?.({
                    title: "Удалить событие из календаря?",
                    message: `«${name}» · ${time} · ${target}. Событие будет удалено. Задача останется без изменений.`,
                    label: "Удалить событие",
                });
                if (!accepted || approved !== body || !panel.open || !panel.isConnected) return;
            }
            body.set("confirm", "yes");
            finish(change === "delete" ? "Удаляем событие…" : "Отправляем событие…");
            const result = await post("confirm", body);
            if (result.error_code === "change_reauth") {
                find("[data-event-reauth]").hidden = false;
                finish("Нужно снова войти в Яндекс Календарь.");
            } else if (result.error_code === "change_limited") {
                finish("Яндекс временно ограничил запросы. Попробуйте позже.");
            } else if (result.state === "reauth" || (result.state === "failed" && result.error_code === "write_refused")) {
                pending = false;
                refreshQueued = false;
                await refresh();
                if (!form.hidden && !connections.hidden) {
                    status.textContent = "Войдите в календарь заново. Задача сохранена.";
                    connections.open = true;
                    connections.querySelector("summary").focus();
                }
            } else if (result.error_code === "change_conflict") {
                finish("Событие изменилось или удалено. Откройте его заново.");
            } else if (result.error_code === "change_refused") {
                finish("Календарь отклонил изменение. Проверьте доступ к событию.");
            } else {
                finish(result.state === "succeeded" ? outcomes[change] : unconfirmed);
            }
        } catch (error) {
            finish(error.messageForUser || unconfirmed);
        } finally {
            resume();
        }
    });
    if (panel.open) {
        find("summary").focus();
        refresh();
    }
})();
