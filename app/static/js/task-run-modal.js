/* Launch feedback only: admission, authorization and progress stay on the server. */
(() => {
    "use strict";
    const modal = document.querySelector("[data-task-run-modal]");
    if (!modal) return;
    const body = modal.querySelector("[data-task-run-modal-body]");
    const title = modal.querySelector("[data-task-run-modal-title]");
    const taskLink = modal.querySelector("[data-task-run-task-link]");
    const retryButton = modal.querySelector("[data-task-run-retry]");
    const toasts = document.querySelector("[data-task-run-toasts]");
    const POLL_OPEN = 3000;
    const POLL_BACKGROUND = 5000;
    const LIVE = new Set(["pending", "running"]);
    const admitting = new Set();
    const watches = new Map();
    const originalButtons = new WeakMap();
    let current = null;
    let selection = 0;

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

    function closeModal() {
        if (modal.open) modal.close();
    }

    function setRetry(callback) {
        retryButton.hidden = typeof callback !== "function";
        retryButton.onclick = typeof callback === "function" ? callback : null;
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
        setRetry(null);
        body.replaceChildren();
        const row = document.createElement("p");
        row.className = "task-run-modal-loading";
        row.append(text("span", "", "task-run-modal-spinner"), text("span", "Отправляем запуск…"));
        body.append(row);
    }

    function showError(payload, retry) {
        setRetry(retry);
        body.replaceChildren();
        const box = document.createElement("section");
        box.className = "task-run-modal-error";
        box.setAttribute("role", "alert");
        box.append(text("p", payload.title || "Запуск не начат", "task-run-modal-error-title"));
        if (payload.message) box.append(text("p", payload.message));
        if (payload.hint) box.append(text("p", payload.hint, "task-run-modal-error-hint"));
        if (payload.code) box.append(text("p", `Код: ${payload.code}`, "task-run-modal-error-code"));
        if (payload.auth_url) {
            const link = text("a", payload.auth_label || "Перейти к подключениям", "ui-control task-run-modal-auth");
            link.href = payload.auth_url;
            link.target = "_blank";
            link.rel = "noopener";
            box.append(link);
        }
        body.append(box);
    }

    function formsFor(taskUrl) {
        return Array.from(document.querySelectorAll("form[data-task-run-form]"))
            .filter(form => form.dataset.taskRunTaskUrl === taskUrl);
    }

    function updateControls(watched, data) {
        // Retain the admission key while the outcome is uncertain. Only a
        // confirmed terminal receipt makes a later click a new request.
        const nextKey = data.terminal
            ? Array.from(window.crypto.getRandomValues(new Uint32Array(4)), value => value.toString(16)).join("-")
            : null;
        for (const form of formsFor(watched.taskUrl)) {
            const button = form.querySelector("button[type='submit']");
            if (button) {
                if (!originalButtons.has(button)) originalButtons.set(button, button.innerHTML);
                button.classList.toggle("task-hub-run-btn--active", !data.terminal);
                button.disabled = !data.terminal;
                if (data.terminal) button.innerHTML = originalButtons.get(button);
                else {
                    const label = document.createTextNode(data.status === "pending" ? "В очереди" : "Выполняется");
                    const spinner = document.createElement("span");
                    spinner.className = "task-hub-run-spinner";
                    spinner.setAttribute("aria-hidden", "true");
                    button.replaceChildren(spinner, label);
                }
            }
            if (nextKey) {
                form.elements.request_key.value = nextKey;
                // A waiting-run replacement is a one-time intent. A subsequent
                // manual run goes through ordinary admission again.
                if (form.elements.replace_run_id) form.elements.replace_run_id.disabled = true;
            }
        }
        for (const trigger of document.querySelectorAll("[data-task-run-open]")) {
            if (trigger.dataset.taskRunStatusUrl !== watched.statusUrl) continue;
            trigger.classList.toggle("task-hub-run-btn--active", !data.terminal);
            if (data.terminal) {
                trigger.textContent = data.status_label || data.status;
            } else {
                const label = document.createTextNode(data.status_label || data.status || "");
                const spinner = document.createElement("span");
                spinner.className = "task-hub-run-spinner";
                spinner.setAttribute("aria-hidden", "true");
                trigger.replaceChildren(spinner, label);
            }
        }
    }

    function renderStatus(watched) {
        if (current !== watched || !watched.data) return;
        body.innerHTML = watched.data.html || "";
        title.textContent = watched.data.title || watched.taskTitle;
        taskLink.href = watched.taskUrl;
    }

    function applyStatus(watched, data) {
        watched.data = data;
        watched.status = data.status;
        watched.terminal = Boolean(data.terminal);
        updateControls(watched, data);
        renderStatus(watched);
        if (watched.terminal && !watched.notified) {
            watched.notified = true;
            toast(data.tone, `${watched.taskTitle}: ${data.outcome_title || data.status_label}`,
                data.outcome_message || "");
        }
    }

    function schedule(watched) {
        if (watched.timer) window.clearTimeout(watched.timer);
        watched.timer = null;
        if (!watched.terminal) {
            const delay = modal.open && current === watched ? POLL_OPEN : POLL_BACKGROUND;
            watched.timer = window.setTimeout(() => poll(watched), delay);
        }
    }

    async function poll(watched) {
        if (watched.terminal || watched.polling) return;
        if (watched.timer) window.clearTimeout(watched.timer);
        watched.timer = null;
        watched.polling = true;
        try {
            const response = await fetch(watched.statusUrl, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
                cache: "no-store",
            });
            if (!response.ok || response.redirected) throw new Error(`http_${response.status}`);
            const data = await response.json();
            if (!data || data.ok !== true) throw new Error("shape");
            applyStatus(watched, data);
        } catch (_) {
            if (current === watched && !body.querySelector(".task-run-modal-network")) {
                body.append(text("p", "Нет связи с сервером. Пробуем снова…", "task-run-modal-network"));
            }
        } finally {
            watched.polling = false;
            schedule(watched);
        }
    }

    function watchRun(statusUrl, taskUrl, taskTitle) {
        let watched = watches.get(statusUrl);
        if (!watched) {
            watched = { statusUrl, taskUrl, taskTitle, status: "pending", terminal: false, timer: null, polling: false, data: null };
            watches.set(statusUrl, watched);
        }
        return watched;
    }

    function showWatch(watched) {
        selection += 1;
        current = watched;
        setRetry(null);
        openModal(watched.taskTitle);
        taskLink.href = watched.taskUrl;
        if (watched.data) renderStatus(watched);
        else {
            body.replaceChildren(text("p", "Загружаем ход выполнения…", "task-run-modal-loading"));
        }
        poll(watched);
    }

    async function startRun(form) {
        const taskUrl = form.dataset.taskRunTaskUrl;
        const active = Array.from(watches.values()).find(watch => watch.taskUrl === taskUrl && LIVE.has(watch.status));
        if (active) {
            showWatch(active);
            return;
        }
        if (admitting.has(taskUrl)) return;
        admitting.add(taskUrl);
        const buttons = formsFor(taskUrl).map(item => item.querySelector("button[type='submit']")).filter(Boolean);
        buttons.forEach(button => { button.disabled = true; });
        const selected = ++selection;
        current = null;
        openModal(form.dataset.taskRunTitle || "Задача");
        showLoading();
        taskLink.href = taskUrl;
        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
                credentials: "same-origin",
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data || data.ok !== true) {
                const structured =
                    data && typeof data === "object" && (data.title || data.message || data.hint || data.code);
                if (selection === selected) showError(structured ? data : {
                    title: "Запуск не начат",
                    message: `Сервер ответил кодом ${response.status}.`,
                    hint: "Обновите страницу и попробуйте снова.",
                    task_url: taskUrl,
                }, () => startRun(form));
                return;
            }
            const watched = watchRun(data.status_url, data.task_url, form.dataset.taskRunTitle || "Задача");
            watched.status = data.status;
            // Arm the history block on this page: it only polls while a live
            // run is in its DOM, which a modal launch does not add by itself.
            window.dispatchEvent(new CustomEvent("task-run-admitted", {detail: {taskUrl: data.task_url}}));
            if (selection === selected) current = watched;
            // Reflect admission even if the first status poll is unavailable.
            updateControls(watched, {status: data.status, terminal: !LIVE.has(data.status)});
            await poll(watched);
        } catch (_) {
            if (selection === selected) showError({
                title: "Нет связи с сервером",
                message: "Подтверждение запуска не получено.",
                hint: "Повторная отправка проверит тот же запрос и не создаст дубликат.",
                task_url: taskUrl,
            }, () => startRun(form));
        } finally {
            admitting.delete(taskUrl);
            buttons.forEach(button => { button.disabled = false; });
        }
    }

    function startWatch(trigger) {
        const watched = watchRun(trigger.dataset.taskRunStatusUrl,
            trigger.dataset.taskRunTaskUrl, trigger.dataset.taskRunTitle || "Задача");
        showWatch(watched);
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
        // Closing changes only the observation cadence, never the worker.
        if (current && !current.terminal) schedule(current);
    });
    window.addEventListener("pagehide", () => {
        for (const watched of watches.values()) {
            if (watched.timer) window.clearTimeout(watched.timer);
        }
    }, {once: true});
})();
