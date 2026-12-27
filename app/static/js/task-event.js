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
    const cancel = find("[data-event-cancel]");
    const connections = find("[data-event-connections]");
    const choices = find("[data-event-destinations]");
    const unconfirmed = "Результат не подтверждён. Проверьте календарь. Повторной отправки не будет.";
    let pending, approved;

    async function post(operation, body) {
        const response = await fetch(form.action.replace(/preview$/, operation), {
            method: "POST", body, credentials: "same-origin", mode: "same-origin",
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
        if (pending || !panel.open) return;
        pending = true;
        preview.disabled = true;
        status.textContent = "Проверяем календари…";
        const body = new FormData();
        for (const name of ["_csrf", "context", "expected_version"]) body.set(name, form.elements[name].value);
        try {
            const result = await post("destinations", body);
            if (result.linked) {
                finish(result.linked === "synced" ? "Событие уже добавлено." : unconfirmed);
                return;
            }
            if (result.disabled) {
                finish("Запись в календарь выключена. Задача сохранена.");
                return;
            }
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
            status.textContent = result.choices.length ? "" : "Подключите календарь с правом записи.";
            if (!result.choices.length) connections.open = true;
            preview.disabled = !result.choices.length;
            cancel.textContent = "Отмена";
        } catch (error) {
            finish(error.messageForUser || "Не удалось получить список календарей. Задача сохранена.");
        } finally {
            pending = false;
        }
    }

    panel.addEventListener("toggle", () => {
        if (panel.open) refresh();
        else {
            approved = null;
            form.hidden = review.hidden = true;
        }
    });
    document.getElementById("source-connect-dialog").addEventListener("close", refresh);
    cancel.addEventListener("click", () => {
        approved = null;
        preview.disabled = true;
        form.hidden = review.hidden = true;
        panel.open = false;
        find("summary").focus();
    });
    find("[data-event-back]").addEventListener("click", () => {
        edit();
        preview.focus();
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (pending || preview.disabled) return;
        pending = true;
        preview.disabled = true;
        const body = new FormData(form);
        status.textContent = "Проверяем событие…";
        try {
            const result = await post("preview", body);
            if (!panel.open || !result.confirmation) return;
            status.textContent = "";
            find("[data-event-to]").textContent = result.destination;
            find("[data-event-title]").textContent = result.title;
            find("[data-event-time]").textContent = result.start + " – " + result.end + " · " + result.timezone;
            body.set("confirmation", result.confirmation);
            approved = body;
            form.hidden = true;
            review.hidden = false;
            find("#event-review-heading").focus();
        } catch (error) {
            status.textContent = error.messageForUser || "Проверка недоступна. Задача сохранена.";
        } finally {
            pending = false;
            preview.disabled = false;
        }
    });
    confirm.addEventListener("click", async () => {
        if (pending || !approved) return;
        pending = true;
        const body = approved;
        body.set("confirm", "yes");
        finish("Отправляем событие…");
        try {
            const result = await post("confirm", body);
            if (result.state === "reauth") {
                finish("Войдите в календарь заново. Задача сохранена.");
            } else {
                finish(result.state === "succeeded" ? "Событие добавлено в календарь." : unconfirmed);
            }
        } catch (error) {
            finish(error.messageForUser || unconfirmed);
        } finally {
            pending = false;
        }
    });
    if (panel.open) {
        find("summary").focus();
        refresh();
    }
})();
