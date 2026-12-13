/* Launch feedback only: admission, authorization and progress stay on the server. */
(() => {
    "use strict";
    const modal = document.querySelector("[data-task-run-modal]");
    if (!modal) return;
    const body = modal.querySelector("[data-task-run-modal-body]");
    const title = modal.querySelector("[data-task-run-modal-title]");
    const taskLink = modal.querySelector("[data-task-run-task-link]");
    const stopButton = modal.querySelector("[data-task-run-stop]");
    const retryButton = modal.querySelector("[data-task-run-retry]");
    const noteEl = modal.querySelector("[data-task-run-note]");
    const footerClose = modal.querySelector("[data-task-run-footer-close]");
    const headerClose = modal.querySelector(".task-run-modal-close");
    const toasts = document.querySelector("[data-task-run-toasts]");
    const embeddedFooter = document.querySelector("[data-task-run-footer]");
    const efTitle = embeddedFooter?.querySelector("[data-task-run-ef-title]") || null;
    const efPct = embeddedFooter?.querySelector("[data-task-run-ef-pct]") || null;
    const efTrack = embeddedFooter?.querySelector("[data-task-run-ef-track]") || null;
    const efFill = embeddedFooter?.querySelector("[data-task-run-ef-fill]") || null;
    const efDetail = embeddedFooter?.querySelector("[data-task-run-ef-detail]") || null;
    const efStop = embeddedFooter?.querySelector("[data-task-run-ef-stop]") || null;
    const efDismiss = embeddedFooter?.querySelector("[data-task-run-ef-dismiss]") || null;
    const DEFAULT_NOTE = "Окно можно закрыть: задача продолжит выполняться на сервере, а итог придёт уведомлением.";
    const PROMPT_STOP_NOTE = "Задача сейчас выполняется. Вы можете остановить работу или свернуть окно.";
    const POLL_OPEN = 3000;
    const POLL_BACKGROUND = 5000;
    const LIVE = new Set(["pending", "running"]);
    const admitting = new Set();
    const watches = new Map();
    const originalButtons = new WeakMap();
    let current = null;
    let selection = 0;

    function useEmbeddedFooter() {
        return Boolean(embeddedFooter && (document.body?.dataset.embedded === "1" || window.self !== window.top));
    }

    function resolveCsrf(sourceEl) {
        if (sourceEl?.elements?._csrf?.value) return sourceEl.elements._csrf.value;
        if (sourceEl?.dataset?.taskRunCsrf) return sourceEl.dataset.taskRunCsrf;
        if (embeddedFooter?.dataset?.csrf) return embeddedFooter.dataset.csrf;
        if (modal.dataset.taskRunCsrf) return modal.dataset.taskRunCsrf;
        return document.querySelector('input[name="_csrf"]')?.value || "";
    }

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

    function syncStopButton(watched) {
        // A placeholder watch is not evidence that a run is active. Only a
        // confirmed admission or status receipt can enable live controls.
        const active = Boolean(watched && (watched.admitted || watched.data) && !watched.terminal && LIVE.has(watched.status));
        if (stopButton) {
            const showStop = Boolean(active && watched.cancelUrl && watched.canCancel !== false);
            stopButton.hidden = !showStop;
            stopButton.disabled = Boolean(watched?.cancelling);
            stopButton.textContent = watched?.cancelling ? "Останавливаем…" : "Остановить работу";
        }
        if (taskLink) taskLink.hidden = true;
        if (footerClose) footerClose.textContent = active ? "Свернуть" : "Закрыть";
        if (headerClose) {
            headerClose.setAttribute("aria-label", active ? "Свернуть окно запуска" : "Закрыть окно запуска");
            headerClose.title = active ? "Свернуть" : "Закрыть";
        }
        if (noteEl) {
            noteEl.hidden = !active;
            noteEl.textContent = active && watched.promptStop ? PROMPT_STOP_NOTE : DEFAULT_NOTE;
        }
    }

    function setEmbeddedFooterVisible(visible) {
        if (!embeddedFooter) return;
        embeddedFooter.hidden = !visible;
        document.body?.classList.toggle("has-task-run-footer", Boolean(visible));
    }

    function renderEmbeddedFooterLoading(taskTitle) {
        if (!useEmbeddedFooter()) return;
        setEmbeddedFooterVisible(true);
        if (efTitle) efTitle.textContent = taskTitle ? `Запуск: ${taskTitle}` : "Запуск…";
        if (efPct) efPct.textContent = "";
        if (efTrack) {
            efTrack.dataset.stages = "1";
            efTrack.dataset.state = "pending";
            efTrack.dataset.indeterminate = "1";
            efTrack.removeAttribute("aria-valuenow");
            efTrack.setAttribute("aria-valuetext", "Отправляем запуск");
        }
        if (efFill) efFill.style.width = "";
        if (efDetail) {
            efDetail.textContent = "Отправляем запуск…";
            efDetail.hidden = false;
        }
        if (efStop) efStop.hidden = true;
        if (efDismiss) efDismiss.hidden = true;
    }

    function renderEmbeddedFooterError(payload) {
        if (!useEmbeddedFooter()) return;
        setEmbeddedFooterVisible(true);
        const heading = payload.title || "Запуск не начат";
        const msg = [payload.message, payload.hint].filter(Boolean).join(" ");
        if (efTitle) efTitle.textContent = heading;
        if (efPct) efPct.textContent = "";
        if (efTrack) {
            efTrack.dataset.stages = "1";
            efTrack.dataset.state = "failed";
            delete efTrack.dataset.indeterminate;
            efTrack.setAttribute("aria-valuenow", "0");
            efTrack.removeAttribute("aria-valuetext");
        }
        if (efFill) efFill.style.width = "0%";
        if (efDetail) {
            efDetail.textContent = msg;
            efDetail.hidden = !msg;
        }
        if (efStop) efStop.hidden = true;
        if (efDismiss) efDismiss.hidden = false;
    }

    function renderEmbeddedFooter(watched) {
        if (!useEmbeddedFooter() || current !== watched || !watched.data) return;
        const data = watched.data;
        const cp = data.combined_progress || {
            title: data.outcome_title || data.status_label || data.status,
            detail: data.outcome_message || "",
            percent: data.terminal ? 100 : null,
            stages: 1,
            state: data.status,
            live: !data.terminal,
        };
        setEmbeddedFooterVisible(true);
        if (efTitle) efTitle.textContent = cp.title || watched.taskTitle;
        if (efPct) efPct.textContent = typeof cp.percent === "number" ? `${cp.percent}%` : "";
        if (efTrack) {
            efTrack.dataset.stages = String(cp.stages === 2 ? 2 : 1);
            efTrack.dataset.state = cp.state || data.status || "running";
            if (typeof cp.percent === "number") {
                delete efTrack.dataset.indeterminate;
                efTrack.setAttribute("aria-valuenow", String(cp.percent));
                efTrack.removeAttribute("aria-valuetext");
                if (efFill) efFill.style.width = `${cp.percent}%`;
            } else {
                efTrack.dataset.indeterminate = "1";
                efTrack.removeAttribute("aria-valuenow");
                efTrack.setAttribute("aria-valuetext", cp.title || "Выполняется");
                if (efFill) efFill.style.width = "";
            }
        }
        if (efDetail) {
            const detailText = cp.detail || "";
            efDetail.textContent = detailText;
            efDetail.hidden = !detailText;
        }
        if (efStop) {
            const showStop = Boolean(!data.terminal && watched.cancelUrl && watched.canCancel !== false);
            efStop.hidden = !showStop;
            efStop.disabled = Boolean(watched.cancelling);
            const stopLabel = watched.cancelling ? "Прерываем…" : "Прервать";
            efStop.setAttribute("aria-label", stopLabel);
            efStop.title = stopLabel;
        }
        if (efDismiss) efDismiss.hidden = !data.terminal;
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
        syncStopButton(null);
        body.replaceChildren();
        const row = document.createElement("p");
        row.className = "task-run-modal-loading";
        row.append(text("span", "", "task-run-modal-spinner"), text("span", "Отправляем запуск…"));
        body.append(row);
    }

    function showError(payload, retry) {
        if (useEmbeddedFooter()) {
            renderEmbeddedFooterError(payload);
            return;
        }
        setRetry(retry);
        // No run was admitted, so there is nothing to minimize or watch.
        syncStopButton(null);
        if (taskLink) {
            const showTaskLink = Boolean(payload.task_url && document.body?.dataset.embedded !== "1");
            taskLink.hidden = !showTaskLink;
            if (payload.task_url) taskLink.href = payload.task_url;
        }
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
            link.dataset.taskRunReconnect = "";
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
                // Keep active button clickable so clicking "Выполняется" opens stop prompt / footer.
                button.disabled = false;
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
        if (useEmbeddedFooter()) {
            renderEmbeddedFooter(watched);
            return;
        }
        body.innerHTML = watched.data.html || "";
        title.textContent = watched.data.title || watched.taskTitle;
        taskLink.href = watched.taskUrl;
        syncStopButton(watched);
    }

    function applyStatus(watched, data) {
        watched.data = data;
        watched.status = data.status;
        watched.terminal = Boolean(data.terminal);
        if (typeof data.can_cancel === "boolean") watched.canCancel = data.can_cancel;
        if (data.cancel_url) watched.cancelUrl = data.cancel_url;
        if (watched.terminal) watched.cancelling = false;
        updateControls(watched, data);
        renderStatus(watched);
        if (watched.terminal && !watched.notified) {
            watched.notified = true;
            toast(data.tone, `${watched.taskTitle}: ${data.outcome_title || data.status_label}`,
                data.outcome_message || "");
            if (watched.status === "cancelled") {
                window.dispatchEvent(new CustomEvent("task-run-cancelled", {
                    detail: {taskUrl: watched.taskUrl, statusUrl: watched.statusUrl, runId: data.run_id}
                }));
            }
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

    function watchRun(statusUrl, taskUrl, taskTitle, opts = {}) {
        let watched = watches.get(statusUrl);
        if (!watched) {
            watched = {
                statusUrl,
                taskUrl,
                taskTitle,
                cancelUrl: opts.cancelUrl || statusUrl.replace(/\/status(?:\?.*)?$/, "/cancel"),
                canCancel: opts.canCancel !== undefined ? opts.canCancel : true,
                csrf: opts.csrf || "",
                promptStop: Boolean(opts.promptStop),
                cancelling: false,
                status: "pending",
                terminal: false,
                timer: null,
                polling: false,
                data: null,
            };
            watches.set(statusUrl, watched);
        } else {
            if (opts.cancelUrl) watched.cancelUrl = opts.cancelUrl;
            if (opts.csrf) watched.csrf = opts.csrf;
            if (opts.promptStop !== undefined) watched.promptStop = Boolean(opts.promptStop);
        }
        return watched;
    }

    async function cancelRun(watched, triggerEl) {
        if (!watched || !watched.cancelUrl || watched.cancelling || watched.terminal) return;
        watched.cancelling = true;
        if (current === watched) {
            syncStopButton(watched);
            renderEmbeddedFooter(watched);
        }
        const payload = new FormData();
        const csrfToken = watched.csrf || resolveCsrf(triggerEl);
        if (csrfToken) payload.set("_csrf", csrfToken);
        try {
            const response = await fetch(watched.cancelUrl, {
                method: "POST",
                body: payload,
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
                credentials: "same-origin",
            });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data || data.ok !== true) {
                throw new Error((data && data.message) || `http_${response.status}`);
            }
            if (watched.timer) {
                window.clearTimeout(watched.timer);
                watched.timer = null;
            }
            watched.cancelling = false;
            await poll(watched);
            if (!watched.terminal) {
                applyStatus(watched, {
                    ...(watched.data || {}),
                    ok: true,
                    run_id: data.run_id,
                    status: "cancelled",
                    status_label: data.status_label || "Отменён",
                    terminal: true,
                    tone: "quiet",
                    outcome_title: "Отменён",
                    outcome_message: "",
                    task_url: watched.taskUrl,
                });
            }
            window.dispatchEvent(new CustomEvent("task-run-cancelled", {
                detail: { taskUrl: watched.taskUrl, statusUrl: watched.statusUrl, runId: data.run_id }
            }));
            if (window.self !== window.top) {
                window.parent.postMessage({ type: "task-editor-saved" }, window.location.origin);
            }
        } catch (_) {
            watched.cancelling = false;
            if (current === watched) {
                syncStopButton(watched);
                renderEmbeddedFooter(watched);
            }
            toast("error", `${watched.taskTitle}: не удалось остановить запуск`, "Попробуйте ещё раз или обновите страницу.");
        }
    }

    function showWatch(watched) {
        selection += 1;
        current = watched;
        if (useEmbeddedFooter()) {
            renderEmbeddedFooter(watched);
            poll(watched);
            return;
        }
        setRetry(null);
        openModal(watched.taskTitle);
        taskLink.href = watched.taskUrl;
        syncStopButton(watched);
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
            active.promptStop = true;
            showWatch(active);
            return;
        }
        if (admitting.has(taskUrl)) return;
        admitting.add(taskUrl);
        const buttons = formsFor(taskUrl).map(item => item.querySelector("button[type='submit']")).filter(Boolean);
        buttons.forEach(button => { button.disabled = true; });
        const selected = ++selection;
        current = null;
        const embeddedMode = useEmbeddedFooter();
        if (embeddedMode) {
            renderEmbeddedFooterLoading(form.dataset.taskRunTitle || "Задача");
        } else {
            openModal(form.dataset.taskRunTitle || "Задача");
            showLoading();
            taskLink.href = taskUrl;
        }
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
            const watched = watchRun(data.status_url, data.task_url, form.dataset.taskRunTitle || "Задача", {
                cancelUrl: data.cancel_url,
                canCancel: data.can_cancel,
                csrf: resolveCsrf(form),
                promptStop: false,
            });
            watched.status = data.status;
            watched.admitted = true;
            // Arm the history block on this page: it only polls while a live
            // run is in its DOM, which a modal launch does not add by itself.
            window.dispatchEvent(new CustomEvent("task-run-admitted", {detail: {taskUrl: data.task_url}}));
            if (selection === selected) current = watched;
            // Reflect admission even if the first status poll is unavailable.
            updateControls(watched, {status: data.status, terminal: !LIVE.has(data.status)});
            if (!embeddedMode && selection === selected) syncStopButton(watched);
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
            trigger.dataset.taskRunTaskUrl, trigger.dataset.taskRunTitle || "Задача", {
                cancelUrl: trigger.dataset.taskRunCancelUrl,
                csrf: resolveCsrf(trigger),
                promptStop: trigger.dataset.taskRunPromptStop === "1",
            });
        showWatch(watched);
    }

    document.addEventListener("submit", (event) => {
        const form = event.target.closest("form[data-task-run-form]");
        if (!form || event.defaultPrevented) return;
        event.preventDefault();
        startRun(form);
    });

    function reconnectNextStep() {
        return retryButton.hidden ? "закройте окно и запустите задачу снова" : "вернитесь к запуску и нажмите «Повторить»";
    }

    function prepareReconnectFrame(frame, help) {
        // Reapply the compact shell after same-origin forms or Telegram recovery
        // navigate inside the frame. Never inspect an external provider page.
        let doc;
        try {
            if (frame.contentWindow.location.origin !== window.location.origin) return;
            doc = frame.contentDocument;
            if (!doc?.head || !doc.body) return;
        } catch (_) { return; }
        const style = doc.createElement("style");
        style.textContent = `
            .shell-sidebar, .shell-page-heading, .settings-sidebar { display: none !important; }
            .shell-layout { display: block !important; }
            .shell-content { padding: 12px !important; }
            .settings-layout { display: block !important; margin-top: 0 !important; }
        `;
        doc.head.append(style);
        doc.addEventListener("click", event => {
            const link = event.target.closest('a[href^="/connections/"][href*="/authorize"]');
            if (!link) return;
            event.preventDefault();
            // Provider consent cannot be embedded by most OAuth services.
            window.open(link.href, "_blank", "popup,noopener,width=600,height=720");
            help.textContent = `Подтвердите доступ в окне сервиса, затем ${reconnectNextStep()}. Если окно не открылось, разрешите всплывающие окна.`;
        });
        doc.addEventListener("submit", event => {
            const form = event.target;
            if (!form.matches('form[action$="/oauth/start"]')) return;
            // Let the browser submit the existing CSRF-protected form; OAuth
            // redirects must not replace the embedded task UI.
            form.target = "_blank";
            form.rel = "noopener";
            help.textContent = `Подтвердите доступ в окне сервиса, затем ${reconnectNextStep()}.`;
        });
    }

    function openReconnect() {
        let panel = body.querySelector("[data-task-run-reconnect-panel]");
        if (!panel) {
            panel = document.createElement("section");
            panel.className = "task-run-reconnect-panel";
            panel.dataset.taskRunReconnectPanel = "";
            const help = text("p", `Выберите подключение и обновите его, затем ${reconnectNextStep()}.`, "task-run-reconnect-help");
            help.setAttribute("role", "status");
            panel.append(help);
            const back = text("button", "Вернуться к запуску", "ui-control");
            back.type = "button";
            back.dataset.taskRunReconnectBack = "";
            panel.append(back);
            const frame = document.createElement("iframe");
            frame.className = "task-run-reconnect-frame";
            frame.title = "Обновление подключения";
            frame.addEventListener("load", () => prepareReconnectFrame(frame, help));
            frame.src = "/web/settings?tab=connections&embedded=1";
            panel.append(frame);
            body.append(panel);
        }
        panel.hidden = false;
        panel.querySelector("button")?.focus();
    }

    document.addEventListener("click", (event) => {
        const reconnect = event.target.closest("[data-task-run-reconnect]");
        if (reconnect && body.contains(reconnect)) {
            event.preventDefault();
            openReconnect();
            return;
        }
        if (event.target.closest("[data-task-run-reconnect-back]")) {
            event.preventDefault();
            body.querySelector("[data-task-run-reconnect-panel]").hidden = true;
            body.querySelector("[data-task-run-reconnect]")?.focus();
            return;
        }
        const trigger = event.target.closest("[data-task-run-open]");
        if (trigger) {
            event.preventDefault();
            startWatch(trigger);
            return;
        }
        if (event.target.closest("[data-task-run-stop]")) {
            event.preventDefault();
            cancelRun(current, event.target.closest("[data-task-run-stop]"));
            return;
        }
        if (event.target.closest("[data-task-run-ef-stop]")) {
            event.preventDefault();
            cancelRun(current, event.target.closest("[data-task-run-ef-stop]"));
            return;
        }
        if (event.target.closest("[data-task-run-ef-dismiss]")) {
            event.preventDefault();
            setEmbeddedFooterVisible(false);
            return;
        }
        if (event.target.closest("[data-task-run-close]")) {
            event.preventDefault();
            closeModal();
        }
    });

    window.addEventListener("task-run-cancelled", (event) => {
        const statusUrl = event.detail && event.detail.statusUrl;
        if (!statusUrl) return;
        const watched = watches.get(statusUrl);
        if (watched && !watched.terminal) {
            void poll(watched);
        }
    });

    if (useEmbeddedFooter() && embeddedFooter.dataset.activeStatusUrl) {
        const watched = watchRun(
            embeddedFooter.dataset.activeStatusUrl,
            embeddedFooter.dataset.taskUrl,
            embeddedFooter.dataset.taskTitle || "Задача",
            {
                cancelUrl: embeddedFooter.dataset.activeCancelUrl,
                csrf: embeddedFooter.dataset.csrf || "",
            }
        );
        current = watched;
        setEmbeddedFooterVisible(true);
        void poll(watched);
    }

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
