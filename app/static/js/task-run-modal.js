/* Launch feedback only: admission, authorization and progress stay on the server. */
(() => {
    "use strict";
    const modal = document.querySelector("[data-task-run-modal]");
    if (!modal) return;
    const body = modal.querySelector("[data-task-run-modal-body]");
    const title = modal.querySelector("[data-task-run-modal-title]");
    const taskLink = modal.querySelector("[data-task-run-task-link]");
    const toasts = document.querySelector("[data-task-run-toasts]");
    const POLL_OPEN = 3000;
    const POLL_BACKGROUND = 5000;
    const inFlight = new WeakSet();
    let current = null;

    const text = (tag, value, className) => {
        const node = document.createElement(tag);
        if (className) node.className = className;
        node.textContent = value;
        return node;
    };

    function openModal(label) {
        title.textContent = label || "Задача";
        if (!modal.open) modal.showModal();
    }

    function resetWatch() {
        if (current && current.timer) window.clearTimeout(current.timer);
        current = null;
    }

    function closeModal() {
        if (modal.open) modal.close();
    }

    function toast(tone, heading, message) {
        if (!toasts) return;
        const card = document.createElement("div");
        card.className = `task-run-toast task-run-toast--${tone || "quiet"}`;
        card.setAttribute("role", "status");
        const content = document.createElement("div");
        content.className = "task-run-toast-content";
        content.append(text("p", heading, "task-run-toast-title"));
        if (message) content.append(text("p", message, "task-run-toast-message"));
        const close = text("button", "×", "task-run-toast-close");
        close.type = "button";
        close.setAttribute("aria-label", "Закрыть уведомление");
        close.addEventListener("click", () => card.remove());
        card.append(content, close);
        toasts.append(card);
        window.setTimeout(() => card.remove(), 12000);
    }

    function showLoading() {
        body.replaceChildren();
        const row = document.createElement("p");
        row.className = "task-run-modal-loading";
        row.append(text("span", "", "task-run-modal-spinner"), text("span", "Отправляем запуск…"));
        body.append(row);
    }

    function showError(payload, retry) {
        body.replaceChildren();
        const box = document.createElement("section");
        box.className = "task-run-modal-error";
        box.setAttribute("role", "alert");
        box.append(text("p", payload.title || "Запуск не начат", "task-run-modal-error-title"));
        if (payload.message) box.append(text("p", payload.message));
        if (payload.hint) box.append(text("p", payload.hint, "task-run-modal-error-hint"));
        if (payload.code) box.append(text("p", `Код: ${payload.code}`, "task-run-modal-error-code"));
        const actions = document.createElement("div");
        actions.className = "task-run-modal-error-actions";
        if (payload.task_url) {
            const link = text("a", "Открыть задачу", "ui-control");
            link.href = payload.task_url;
            actions.append(link);
        }
        if (retry) {
            const again = text("button", "Повторить", "ui-button");
            again.type = "button";
            again.addEventListener("click", retry);
            actions.append(again);
        }
        box.append(actions);
        body.append(box);
    }

    function applyStatus(data) {
        if (!current) return;
        body.innerHTML = data.html || "";
        title.textContent = data.title || title.textContent;
        current.status = data.status;
        current.terminal = Boolean(data.terminal);
        if (data.task_url) taskLink.href = data.task_url;
        if (current.terminal) {
            if (current.timer) window.clearTimeout(current.timer);
            current.timer = null;
            toast(data.tone, data.outcome_title || data.status_label, data.outcome_message || "");
        }
    }

    async function poll() {
        if (!current || current.terminal) return;
        const watched = current;
        if (watched.timer) window.clearTimeout(watched.timer);
        watched.timer = null;
        try {
            const response = await fetch(watched.statusUrl, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
                cache: "no-store",
            });
            if (!response.ok || response.redirected) throw new Error(`http_${response.status}`);
            const data = await response.json();
            if (current !== watched) return;
            if (!data || data.ok !== true) throw new Error("shape");
            applyStatus(data);
        } catch (_) {
            if (current !== watched) return;
            if (!body.querySelector(".task-run-modal-network")) {
                body.append(text("p", "Нет связи с сервером. Пробуем снова…", "task-run-modal-network"));
            }
        }
        if (current === watched && !watched.terminal) {
            watched.timer = window.setTimeout(poll, modal.open ? POLL_OPEN : POLL_BACKGROUND);
        }
    }

    async function startRun(form) {
        if (inFlight.has(form)) return;
        inFlight.add(form);
        const button = form.querySelector("button[type='submit']");
        if (button) button.disabled = true;
        resetWatch();
        openModal(form.dataset.taskRunTitle || "Задача");
        showLoading();
        taskLink.href = form.dataset.taskRunTaskUrl || form.action;
        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
                credentials: "same-origin",
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data || data.ok !== true) {
                const payload = data || {
                    ok: false,
                    title: "Запуск не начат",
                    message: `Сервер ответил кодом ${response.status}.`,
                    hint: "Обновите страницу и попробуйте снова.",
                };
                if (payload.task_url) taskLink.href = payload.task_url;
                showError(payload, () => startRun(form));
                return;
            }
            current = {
                runId: data.run_id,
                statusUrl: data.status_url,
                terminal: false,
                status: data.status,
                timer: null,
            };
            taskLink.href = data.task_url || taskLink.href;
            await poll();
        } catch (_) {
            showError(
                {
                    ok: false,
                    title: "Нет связи с сервером",
                    message: "Запуск мог не отправиться.",
                    hint: "Проверьте соединение и повторите попытку.",
                    task_url: form.dataset.taskRunTaskUrl || null,
                },
                () => startRun(form)
            );
        } finally {
            inFlight.delete(form);
            if (button) button.disabled = false;
        }
    }

    function startWatch(trigger) {
        openModal(trigger.dataset.taskRunTitle || "Задача");
        taskLink.href = trigger.dataset.taskRunTaskUrl || taskLink.href;
        resetWatch();
        current = {
            runId: Number(trigger.dataset.runId || 0),
            statusUrl: trigger.dataset.taskRunStatusUrl,
            terminal: false,
            status: "running",
            timer: null,
        };
        body.replaceChildren();
        const row = document.createElement("p");
        row.className = "task-run-modal-loading";
        row.append(text("span", "", "task-run-modal-spinner"), text("span", "Загружаем ход выполнения…"));
        body.append(row);
        poll();
    }

    document.addEventListener("submit", (event) => {
        const form = event.target.closest("form[data-task-run-form]");
        if (!form || event.defaultPrevented) return;
        event.preventDefault();
        startRun(form);
    });

    document.addEventListener("click", (event) => {
        const trigger = event.target.closest("[data-task-run-open]");
        if (trigger) {
            event.preventDefault();
            startWatch(trigger);
            return;
        }
        if (event.target.closest("[data-task-run-close]")) {
            event.preventDefault();
            closeModal();
        }
    });

    modal.addEventListener("click", (event) => {
        if (event.target === modal) closeModal();
    });

    modal.addEventListener("close", () => {
        // The run keeps going on the server. A closed modal keeps a slower poll
        // only long enough to toast the outcome; a terminal run needs nothing.
        if (current && !current.terminal) {
            if (current.timer) window.clearTimeout(current.timer);
            current.timer = window.setTimeout(poll, POLL_BACKGROUND);
        }
    });
})();
