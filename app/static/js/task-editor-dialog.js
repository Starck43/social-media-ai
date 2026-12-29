(() => {
    const dialog = document.querySelector("[data-unified-editor-dialog]");
    const frame = dialog ? dialog.querySelector("iframe") : null;
    const heading = dialog ? dialog.querySelector("#task-dialog-heading") : null;
    const returnManualBtn = dialog ? dialog.querySelector("[data-dialog-return-manual]") : null;
    const dialogCloseBtn = dialog ? dialog.querySelector('header form[method="dialog"] button') : null;
    const loader = dialog ? dialog.querySelector("[data-dialog-loader]") : null;
    let frameResizeObserver = null;
    let closeTimer = null;
    let closeTransition = null;
    let previousFrameDocument = null;
    let isClosing = false;

    function clearCloseTransition() {
        if (closeTimer !== null) clearTimeout(closeTimer);
        closeTimer = null;
        if (closeTransition) dialog.removeEventListener("transitionend", closeTransition);
        closeTransition = null;
    }

    function prefersReducedMotion() {
        return Boolean(
            typeof window.matchMedia === "function" &&
            window.matchMedia("(prefers-reduced-motion: reduce)").matches
        );
    }

    function openDialogAnimated() {
        if (!dialog) return;
        clearCloseTransition();
        isClosing = false;
        if (isCenteredDialog() || prefersReducedMotion()) {
            dialog.classList.remove("is-closing");
            dialog.classList.add("is-open");
            if (!dialog.open) dialog.showModal();
            return;
        }
        if (!dialog.open) {
            dialog.classList.remove("is-open", "is-closing");
            dialog.showModal();
            // Force a layout commit at translateX(100%) before activating the slide-in transition.
            void dialog.offsetWidth;
            requestAnimationFrame(() => {
                if (dialog.open && !isClosing) {
                    dialog.classList.add("is-open");
                }
            });
        } else {
            dialog.classList.remove("is-closing");
            dialog.classList.add("is-open");
        }
    }

    function closeDialogAnimated() {
        if (!dialog || !dialog.open) return;
        if (isCenteredDialog() || prefersReducedMotion()) {
            dialog.close();
            return;
        }
        if (isClosing) return;
        isClosing = true;
        dialog.classList.remove("is-open");
        dialog.classList.add("is-closing");
        const finishClose = () => {
            if (!isClosing) return;
            clearCloseTransition();
            if (dialog.open) dialog.close();
        };
        closeTransition = (event) => {
            if (event.target === dialog && event.propertyName === "transform") {
                finishClose();
            }
        };
        dialog.addEventListener("transitionend", closeTransition);
        closeTimer = window.setTimeout(finishClose, 320);
    }

    function setDialogLoading(loading) {
        if (loader) loader.hidden = !loading;
        if (frame) {
            frame.setAttribute("aria-busy", String(loading));
            frame.inert = loading;
        }
    }

    function navigateFrame(url) {
        previousFrameDocument = frame.contentDocument;
        setDialogLoading(true);
        frame.src = url.href;
    }

    function isCenteredDialog() {
        return Boolean(dialog && dialog.classList.contains("task-editor-dialog--centered"));
    }

    function resetFrameHeight() {
        if (frameResizeObserver) {
            frameResizeObserver.disconnect();
            frameResizeObserver = null;
        }
        if (frame) frame.style.removeProperty("height");
    }

    function visibleMainChildren(main) {
        if (!main || !main.ownerDocument?.defaultView) return [];
        const view = main.ownerDocument.defaultView;
        return Array.from(main.children).filter((el) => {
            const style = view.getComputedStyle(el);
            if (style.display === "none" || style.position === "fixed" || style.position === "absolute") return false;
            return el.getClientRects().length > 0;
        });
    }

    function measureEmbeddedContent(doc) {
        const main = doc?.getElementById("page-content");
        if (!main) return doc?.body ? Math.ceil(doc.body.getBoundingClientRect().height) : 0;
        const style = doc.defaultView.getComputedStyle(main);
        const paddingBottom = parseFloat(style.paddingBottom) || 0;
        const children = visibleMainChildren(main);
        if (!children.length) return Math.ceil(main.getBoundingClientRect().height);
        const mainTop = main.getBoundingClientRect().top;
        let bottom = mainTop;
        children.forEach((child) => {
            bottom = Math.max(bottom, child.getBoundingClientRect().bottom);
        });
        return Math.ceil(bottom - mainTop + paddingBottom);
    }

    function fitCenteredFrame() {
        if (!dialog || !dialog.open || !frame || !isCenteredDialog()) return;
        let doc;
        try {
            doc = frame.contentDocument;
        } catch (_) {
            return;
        }
        if (!doc?.getElementById("page-content")) return;
        const contentHeight = measureEmbeddedContent(doc);
        const header = dialog.querySelector("header");
        const headerHeight = header ? Math.ceil(header.getBoundingClientRect().height) : 0;
        const maxHeight = Math.max(160, window.innerHeight - 32 - headerHeight);
        frame.style.height = `${Math.min(Math.max(contentHeight, 120), maxHeight)}px`;
    }

    function watchCenteredFrame() {
        if (!dialog || !frame || !isCenteredDialog()) return;
        if (frameResizeObserver) {
            frameResizeObserver.disconnect();
            frameResizeObserver = null;
        }
        let doc;
        try {
            doc = frame.contentDocument;
        } catch (_) {
            return;
        }
        const main = doc?.getElementById("page-content");
        const content = visibleMainChildren(main)[0] || main || doc?.body;
        if (content && typeof ResizeObserver === "function") {
            frameResizeObserver = new ResizeObserver(() => fitCenteredFrame());
            frameResizeObserver.observe(content);
        }
        fitCenteredFrame();
    }
    let returnManualHref = "";
    let opener;
    let iframeDirty = false;
    let needsParentRefresh = false;

    function setReturnManual(href) {
        returnManualHref = typeof href === "string" ? href : "";
        if (returnManualBtn) {
            returnManualBtn.hidden = !returnManualHref;
        }
    }

    if (window.self !== window.top && document.body) {
        document.body.dataset.embedded = "1";
        document.querySelectorAll("[data-embedded-field]").forEach((el) => {
            el.value = "1";
        });
    }

    const IGNORED_DIRTY_FIELDS = new Set(["_csrf", "embedded", "expected_version", "confirmation", "close_after_save"]);
    const dirtyForm = document.querySelector("[data-track-dirty]");
    const unsavedPrompt = document.querySelector("[data-unsaved-close-prompt]");
    const pageParams = new URLSearchParams(window.location.search);
    let modalNeedsRefresh = pageParams.get("saved") === "1";

    function formSnapshot(form) {
        if (!form) return "";
        const entries = [];
        for (const el of Array.from(form.elements)) {
            // A disabled Save button changes available actions, never the user's draft.
            if (!el.name || IGNORED_DIRTY_FIELDS.has(el.name) || el.disabled || el.type === "submit") continue;
            if (el.type === "checkbox" || el.type === "radio") {
                if (el.checked) entries.push(`${el.name}=${el.value || "on"}`);
            } else {
                entries.push(`${el.name}=${el.value}`);
            }
        }
        return JSON.stringify(entries);
    }

    let initialDirtySnapshot = dirtyForm ? formSnapshot(dirtyForm) : "";
    const saveButton = dirtyForm?.querySelector("[data-task-save]");
    const isFormDirty = () => Boolean(dirtyForm && (
        dirtyForm.hasAttribute("data-retry-draft") || formSnapshot(dirtyForm) !== initialDirtySnapshot
    ));

    const limitedForms = new Map([...document.querySelectorAll("form[data-limited-edit]")]
        .map(form => [form, formSnapshot(form)]));
    const dirtyLimited = (except = null) => [...limitedForms].some(
        ([form, initial]) => form !== except && (form.hasAttribute("data-retry-draft") || formSnapshot(form) !== initial)
    );
    const confirmDiscard = () => window.uiConfirm?.({
        title: "Оставить изменения несохранёнными?",
        message: "Несохранённые правки будут потеряны.",
        label: "Продолжить без сохранения",
    });
    const confirmedSubmits = new WeakSet();
    for (const form of limitedForms.keys()) {
        form.addEventListener("input", notifyParentDirty);
        form.addEventListener("change", notifyParentDirty);
    }
    if (limitedForms.size) document.addEventListener("submit", async event => {
        const form = event.target;
        if (form !== dirtyForm && !limitedForms.has(form)) return;
        if (confirmedSubmits.delete(form)) return;
        if (!dirtyLimited(form) && (form === dirtyForm || !isFormDirty())) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        const submitter = event.submitter;
        if (!await confirmDiscard() || !form.isConnected) return;
        confirmedSubmits.add(form);
        form.requestSubmit(submitter || undefined);
        confirmedSubmits.delete(form);
    }, true);

    let pendingSave = null;
    function protectScopedExit(event) {
        const save = pendingSave;
        pendingSave = null;
        if ((save && !save.defaultPrevented) || !dirtyLimited()) return;
        event.preventDefault();
        event.returnValue = true;
    }
    if (limitedForms.size) {
        // Guard actual same-tab departures, not clicks: tabs, intercepted
        // actions and opening a link in a new tab must not prompt.
        window.addEventListener("submit", event => {
            const form = event.target;
            const dest = event.submitter?.getAttribute("formtarget") ?? form.target;
            if ((dest && dest !== "_self") || event.defaultPrevented) return;
            if (limitedForms.has(form) || form === dirtyForm) {
                // This real native submit has already passed the independent
                // forms' discard guard above; do not prompt again on its unload.
                pendingSave = event;
                // e.g. a 204 response keeps this page. Never exempt a later exit.
                window.setTimeout(() => { if (pendingSave === event) pendingSave = null; }, 1000);
            }
        });
        const clearPending = () => { pendingSave = null; };
        window.addEventListener("pageshow", clearPending);
        for (const type of ["pointerdown", "keydown", "input"]) {
            document.addEventListener(type, clearPending, true);
        }
    }

    function notifyParentDirty() {
        const dirty = isFormDirty();
        if (saveButton) saveButton.disabled = !dirty || Boolean(dirtyForm.dataset.collectionError);
        if (window.self !== window.top) {
            window.parent.postMessage({ type: "task-editor-dirty", dirty: dirty || dirtyLimited() }, window.location.origin);
        }
        if (limitedForms.size) {
            if (dirtyLimited()) window.addEventListener("beforeunload", protectScopedExit);
            else window.removeEventListener("beforeunload", protectScopedExit);
        }
    }

    if (window.self !== window.top) {
        if (pageParams.get("close") === "1") {
            window.parent.postMessage({ type: "task-editor-close", refresh: true }, window.location.origin);
        } else if (pageParams.get("saved") === "1") {
            window.parent.postMessage({ type: "task-editor-saved" }, window.location.origin);
        }
        const titleHolder = document.querySelector("[data-task-dialog-title]");
        if (titleHolder) {
            window.parent.postMessage(
                { type: "task-editor-title", title: titleHolder.dataset.taskDialogTitle },
                window.location.origin
            );
        }
        window.addEventListener("message", (event) => {
            if (event.origin !== window.location.origin || event.source !== window.parent) return;
            if (event.data?.type === "task-editor-show-unsaved") requestModalClose();
        });
    }

    if (dirtyForm) {
        // Type-specific controls can be docked outside their owning form.
        for (const type of ["input", "change"]) {
            document.addEventListener(type, (event) => {
                if (event.target.form === dirtyForm) notifyParentDirty();
            });
        }
        dirtyForm.addEventListener("task-fields-docked", () => {
            initialDirtySnapshot = formSnapshot(dirtyForm);
            notifyParentDirty();
        }, { once: true });
        dirtyForm.addEventListener("submit", (event) => {
            if (saveButton && !isFormDirty()) {
                event.preventDefault();
                return;
            }
            if (window.self !== window.top) {
                window.parent.postMessage({ type: "task-editor-dirty", dirty: false }, window.location.origin);
            }
        });
    }

    if (dirtyForm || limitedForms.size) notifyParentDirty();

    async function requestModalClose(forceDiscard = false) {
        if (window.self !== window.top) {
            if (!forceDiscard && dirtyLimited()) {
                // Never offer Save for a different POST form.
                if (!await confirmDiscard()) return false;
            } else if (!forceDiscard && unsavedPrompt && isFormDirty()) {
                unsavedPrompt.hidden = false;
                unsavedPrompt.querySelector("[data-unsaved-save-close]")?.focus();
                return true;
            }
            // The host removes the iframe src on a confirmed close; that
            // departure has already been approved by the child dialog.
            window.removeEventListener("beforeunload", protectScopedExit);
            window.parent.postMessage(
                { type: "task-editor-close", refresh: modalNeedsRefresh },
                window.location.origin
            );
            return true;
        }
        return false;
    }

    function selectHubTab(root, tabName, opts = {}) {
        if (!root || !tabName) return;
        if (tabName === "agent" && root.querySelector('[data-hub-tab-btn="chat"]')) tabName = "chat";
        const buttons = root.querySelectorAll("[data-hub-tab-btn]");
        const panes = root.querySelectorAll("[data-hub-tab-pane]");
        if (![...panes].some(pane => pane.dataset.hubTabPane === tabName)) return;
        buttons.forEach((btn) => {
            const active = btn.getAttribute("data-hub-tab-btn") === tabName;
            btn.setAttribute("aria-selected", active ? "true" : "false");
            btn.tabIndex = active ? 0 : -1;
        });
        panes.forEach((pane) => {
            const active = pane.getAttribute("data-hub-tab-pane") === tabName;
            pane.hidden = !active;
            if (active && (tabName === "agent" || tabName === "chat")) {
                const agentFrame = pane.querySelector("[data-hub-agent-frame]");
                if (agentFrame) {
                    const handoffPrompt = (agentFrame.dataset.assistHandoffPrompt || "").trim();
                    const sendHandoff = () => {
                        if (!opts.triggerAssist || agentFrame.dataset.assistPromptSent === "1" || !handoffPrompt) return;
                        agentFrame.dataset.assistPromptSent = "1";
                        try {
                            agentFrame.contentWindow?.postMessage(
                                { type: "task-editor-prompt", text: handoffPrompt },
                                window.location.origin
                            );
                        } catch (_) {}
                    };
                    if (!agentFrame.getAttribute("src") && agentFrame.dataset.src) {
                        delete agentFrame.dataset.assistPromptSent;
                        if (opts.triggerAssist && handoffPrompt) {
                            agentFrame.addEventListener("load", sendHandoff, { once: true });
                        }
                        agentFrame.setAttribute("src", agentFrame.dataset.src);
                    } else {
                        sendHandoff();
                    }
                }
            } else if (active && tabName === "results") {
                const panel = pane.querySelector("[data-task-results-panel]");
                if (panel) {
                    panel.dispatchEvent(new CustomEvent("task-results:load", { bubbles: true }));
                }
            }
        });
        root.dispatchEvent(new CustomEvent("task-editor:tab-change", { detail: { tab: tabName, target: opts.target } }));
    }

    function bindVkCityLookup(root) {
        if (!root || root.dataset.cityBound === "1") return;
        root.dataset.cityBound = "1";
        const city = root.querySelector('[name="city"]');
        const id = root.querySelector('[name="city_id"]');
        const clear = root.querySelector(".task-editor-city-clear");
        const trigger = root.querySelector("[data-popover-trigger]");
        const label = root.querySelector("[data-popover-label]");
        const search = root.querySelector("[data-picker-filter]");
        const panel = search.parentElement;
        const status = panel.querySelector("[data-picker-empty]");
        const all = panel.querySelector('[data-popover-option=""]');
        status.setAttribute("role", "status");
        search.placeholder = "Введите название города";
        search.maxLength = 120;
        let timer, request;
        function refresh() {
            label.textContent = city.value || all.firstElementChild.textContent;
            clear.hidden = !city.value;
            trigger.setAttribute("aria-label", "Искать по городу: " + label.textContent);
        }
        refresh();
        city.form?.addEventListener("reset", () => queueMicrotask(refresh));
        id.addEventListener("input", () => {
            const choice = [...panel.querySelectorAll("[data-popover-option]")]
                .find(item => item.dataset.popoverOption === id.value);
            city.value = choice?.dataset.title || "";
            refresh();
        });
        clear.addEventListener("click", () => {
            all.click();
            trigger.focus();
        });
        function cancel() {
            clearTimeout(timer);
            request?.abort();
        }
        function lookup() {
            cancel();
            if (panel.hidden) return;
            const q = search.value.trim();
            panel.querySelectorAll("[data-title]").forEach(item => item.remove());
            all.hidden = Boolean(q);
            all.setAttribute("aria-selected", String(!city.value));
            status.hidden = false;
            status.textContent = q.length === 1 ? "Введите ещё одну букву" : "Ищем города…";
            if (q.length === 1) return;
            const controller = new AbortController();
            request = controller;
            timer = setTimeout(async () => {
                try {
                    const url = new URL(root.dataset.vkCitiesEndpoint, location.href);
                    url.searchParams.set("q", q);
                    const response = await fetch(url, {signal: controller.signal});
                    const data = await response.json();
                    if (controller.signal.aborted) return;
                    if (!response.ok || !data.cities?.length) {
                        status.textContent = data.hint || data.detail || "Город не найден";
                        return;
                    }
                    status.hidden = true;
                    for (const item of data.cities) {
                        const option = all.cloneNode(true);
                        option.hidden = false;
                        option.dataset.popoverOption = String(item.id);
                        option.dataset.title = item.title;
                        option.setAttribute("aria-selected", String(id.value === String(item.id)));
                        const title = option.firstElementChild;
                        title.dataset.popoverOptionLabel = "";
                        title.textContent = item.title;
                        if (item.region) {
                            const hint = document.createElement("small");
                            hint.className = "ui-muted";
                            hint.textContent = item.region;
                            title.after(hint);
                        }
                        panel.append(option);
                    }
                } catch {
                    if (!controller.signal.aborted) status.textContent = "Поиск городов временно недоступен";
                }
            }, q ? 250 : 0);
        }
        new MutationObserver(() => {
            if (!panel.hidden) {
                search.value = "";
                search.focus();
            }
            lookup();
        }).observe(panel, {attributes: true, attributeFilter: ["hidden"]});
        search.addEventListener("input", () => {
            cancel();
            queueMicrotask(lookup);
        });
        search.addEventListener("keydown", event => {
            if (event.key !== "Enter" || event.isComposing) return;
            event.preventDefault();
            const matches = panel.querySelectorAll("[data-title]");
            if (matches.length === 1) matches[0].click();
            else matches[0]?.focus();
        });
    }

    // Keep the same controls and listeners when the edit pane docks outside its form.
    for (const section of document.querySelectorAll("[data-social-search]")) {
        const fields = section.closest("[data-inline-social-fields], [data-task-editor]");
        let rows = [...fields.querySelectorAll("[data-source-platform]")];
        const search = fields.querySelector("[data-source-search]");
        const more = fields.querySelector("[data-source-more]");
        const phrases = section.querySelector('[name="queries"]');
        const addresses = fields.querySelector('[name="usernames"]');
        const addressRow = fields.querySelector("[data-source-address-row]");
        const addressToggle = addressRow.querySelector("[data-source-address-toggle]");
        const city = fields.querySelector("[data-vk-city-box], [data-inline-vk-city]");
        const tgDiscovery = fields.querySelector("[data-telegram-discovery]");
        const owner = phrases.form;
        const inline = fields.hasAttribute("data-inline-social-fields");
        const platformHint = fields.querySelector("[data-platform-required]");
        const period = fields.querySelector("[data-inline-period-box]");
        const start = fields.querySelector('[name="start_date"]');
        const end = fields.querySelector('[name="end_date"]');
        const windowType = fields.querySelector('[name="window_type"]');
        const matchMode = fields.querySelector("[data-match-mode]");
        const addressPlatform = token => /^(?:@|-100|(?:https?:\/\/)?t\.me\/)/i.test(token) ? "telegram"
            : /^(?:(?:https?:\/\/)?(?:m\.)?vk\.com\/|(?:club|public|event|id)\d+$)/i.test(token) ? "vk" : "";
        const splitAddresses = () => addresses.value.trim().split(/[,\s]+/).filter(Boolean);
        const parked = new Map();
        let previousPlatforms;
        const pageSize = 6;
        let limit = pageSize;
        function syncSources() {
            const active = new Set([...fields.querySelectorAll('input[name="platforms"]:checked:enabled')].map(el => el.value));
            if (previousPlatforms && previousPlatforms.some(key => !active.has(key))) {
                const keep = [];
                for (const token of splitAddresses()) {
                    const key = addressPlatform(token) || (previousPlatforms.length === 1 ? previousPlatforms[0] : "");
                    if (previousPlatforms.includes(key) && !active.has(key)) {
                        if (!parked.has(key)) parked.set(key, []);
                        parked.get(key).push(token);
                    } else keep.push(token);
                }
                addresses.value = keep.join(", ");
            }
            for (const key of active) {
                if (!parked.has(key)) continue;
                addresses.value = [...splitAddresses(), ...parked.get(key)].join(", ");
                parked.delete(key);
            }
            previousPlatforms = [...active];
            const empty = !active.size;
            if (platformHint) platformHint.hidden = !empty;
            for (const box of [fields.querySelector("[data-sources-fieldset]"), section, period]) {
                if (box) box.hidden = box.disabled = empty;
            }
            if (start) start.disabled = empty;
            if (windowType) windowType.disabled = empty;
            const query = search?.value.trim().toLocaleLowerCase() || "";
            let visible = 0, matches = 0, selected = 0;
            const local = new Set();
            for (const row of rows) {
                const input = row.querySelector("input");
                row.hidden = !active.has(row.dataset.sourcePlatform);
                input.disabled = row.hidden;
                if (row.hidden) continue;
                visible++;
                const match = (row.textContent + " " + row.dataset.sourcePlatform + " " +
                    (row.querySelector("[aria-label]")?.getAttribute("aria-label") || "")).toLocaleLowerCase().includes(query);
                if (match) matches++;
                row.classList.toggle("is-filtered", !match || (more && matches > limit));
                if (input.checked) {
                    selected++;
                    local.add(row.dataset.sourcePlatform);
                }
            }
            fields.querySelector("[data-sources-empty]").hidden = visible > 0 || !active.size;
            if (search) {
                fields.querySelector("[data-source-count]").textContent =
                    "Показано " + Math.min(matches, limit) + " из " + matches + " · Выбрано " + selected;
                more.hidden = matches <= limit;
            }
            const labels = {vk: "ВКонтакте", telegram: "Telegram", max: "MAX"};
            const addressEnabled = active.has("vk") || active.has("telegram");
            fields.querySelector("[data-max-setup]").hidden = !active.has("max");
            addressRow.hidden = !addressEnabled;
            if (addressToggle) addressToggle.disabled = !addressEnabled;
            addresses.disabled = !addressEnabled || Boolean(addressToggle && !addressToggle.checked);
            const engagement = fields.querySelector("[data-collection-details-box]");
            if (engagement) {
                engagement.hidden = engagement.disabled = !addressEnabled;
                for (const input of engagement.querySelectorAll('input[type="checkbox"]')) {
                    const providers = [...active].filter(key => key === "vk" ||
                        (key === "telegram" && input.value === "comments"));
                    const label = input.closest("label");
                    label.hidden = input.disabled = !providers.length;
                    label.querySelector("[data-option-platforms]").textContent =
                        active.size > 1 ? " · " + providers.map(key => labels[key]).join(", ") : "";
                }
            }
            let invalidAddress = false;
            for (const token of addresses.disabled ? [] : splitAddresses()) {
                const provider = addressPlatform(token) || (active.size === 1 ? [...active][0] : "");
                const name = token.replace(/^(?:@|(?:https?:\/\/)?(?:(?:m\.)?vk\.com|t\.me)\/)/i, "")
                    .split(/[?#]/)[0].replace(/\/+$/, "");
                const valid = provider === "telegram" ? /^(?:-100\d+|[a-z][a-z0-9_]{0,31})$/i.test(name)
                    : /^[a-z0-9_][a-z0-9_.-]*$/i.test(name);
                if (!valid || !active.has(provider)) invalidAddress = true;
                else local.add(provider);
            }
            const global = [...active].filter(key => !local.has(key));
            const lines = phrases.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
            const hasPhrases = lines.length > 0;
            matchMode.hidden = lines.length < 2;
            matchMode.querySelector('[name="queries_match"]').disabled = matchMode.hidden;
            const badPhrases = lines.length > 50 || lines.some(line => [...line].length > 200);
            const fixed = windowType?.value === "fixed";
            if (end) {
                end.disabled = empty || !fixed;
                end.closest("label").hidden = !fixed;
            }
            const periodError = !empty && start && !start.value ? "Укажите дату начала сбора."
                : fixed && !end?.value ? "Укажите дату окончания периода."
                : fixed && end.value < start.value ? "Дата окончания не может быть раньше даты начала." : "";
            const periodHint = fields.querySelector("[data-period-error]");
            if (periodHint) {
                periodHint.hidden = !periodError;
                periodHint.textContent = periodError;
            }
            if (city) {
                city.hidden = !global.includes("vk");
                for (const el of city.querySelectorAll("input")) el.disabled = city.hidden;
            }
            if (tgDiscovery) tgDiscovery.hidden = !global.includes("telegram");
            const addressHint = "Укажите ссылку vk.com или t.me для выбранной платформы.";
            const maxHint = "Выберите чат или канал MAX. Глобального поиска в MAX нет.";
            const missing = global.map(key => labels[key]).join(", ");
            const hint = [...active].map(key => {
                if (key === "max" && !local.has(key)) return maxHint;
                const action = local.has(key)
                    ? (hasPhrases ? "поиск в выбранных источниках" : "все публикации выбранных источников")
                    : (hasPhrases ? "поиск по доступным публикациям" : "выберите источники или введите фразы");
                return labels[key] + " — " + action + ".";
            });

            section.dataset.scopeError = empty ? "Выберите хотя бы одну платформу."
                : badPhrases ? "Укажите до 50 фраз по 200 символов каждая."
                : invalidAddress ? addressHint : global.includes("max") ? maxHint
                : (missing && !hasPhrases ? "Выберите источники или введите фразы для поиска (" + missing + ")." : "");
            section.querySelector("[data-scope-hint]").textContent = badPhrases || empty
                ? section.dataset.scopeError : hint.join(" ");
            const addressError = fields.querySelector("[data-address-error]");
            addressError.hidden = !invalidAddress;
            addressError.textContent = invalidAddress ? addressHint : "";
            const error = section.dataset.scopeError || periodError;
            if (inline) {
                owner.dataset.collectionError = error;
                notifyParentDirty();
            }
            fields.dataset.collectionPeriodError = periodError;
            for (const [step, blocked] of [["platform", empty], ["sources", section.dataset.scopeError], ["period", periodError]]) {
                const next = fields.querySelector('[data-task-step="' + step + '"] [data-task-next]');
                if (next) next.disabled = Boolean(blocked);
            }
            phrases.setCustomValidity("");
            addresses.setCustomValidity("");
        }
        more?.addEventListener("click", () => {
            const previous = rows.filter(row => !row.hidden && !row.classList.contains("is-filtered"));
            limit += pageSize;
            syncSources();
            rows.find(row => !row.hidden && !row.classList.contains("is-filtered") && !previous.includes(row))
                ?.querySelector("input").focus();
        });
        search?.addEventListener("keydown", event => {
            if (event.key === "Enter") event.preventDefault();
        });
        fields.addEventListener("input", event => {
            if (event.target === search) limit = pageSize;
            if ([search, addresses, phrases, start, end, windowType].includes(event.target)) syncSources();
        });
        fields.addEventListener("change", event => {
            if (event.target.name === "platforms") limit = pageSize;
            syncSources();
            if (event.target === addressToggle && addressToggle.checked && !addresses.disabled) {
                addresses.focus();
            }
        });
        if (addressRow && addressToggle && addresses) {
            addressRow.addEventListener("pointerdown", event => {
                if (addressToggle.disabled || event.target.closest(".ui-choice-with-input-check")) return;
                if (!addressToggle.checked) {
                    event.preventDefault();
                    addressToggle.checked = true;
                    syncSources();
                    addresses.focus();
                }
            });
            addresses.addEventListener("focus", () => {
                if (!addressToggle.disabled && !addressToggle.checked) {
                    addressToggle.checked = true;
                    syncSources();
                }
            });
            addresses.addEventListener("blur", () => {
                if (addressToggle.checked && !addresses.value.trim()) {
                    addressToggle.checked = false;
                    syncSources();
                }
            });
        }
        fields.addEventListener("max:connection", event => {
            const row = event.detail.row;
            if (!row) {
                if (event.detail.disabled) {
                    rows.find(item => item.dataset.chatAddress === event.detail.disabled)?.remove();
                    rows = [...fields.querySelectorAll("[data-source-platform]")];
                    syncSources();
                }
                return;
            }
            const input = row.querySelector("input");
            const old = rows.find(item => item.querySelector("input").value === input.value);
            if (old) old.remove();
            fields.querySelector("[data-inline-source-list]").prepend(row);
            rows = [...fields.querySelectorAll("[data-source-platform]")];
            if (search) search.value = "";
            input.checked = true;
            input.dispatchEvent(new Event("change", {bubbles: true}));
        });
        const picker = city?.querySelector("[data-vk-cities-endpoint]");
        if (picker) bindVkCityLookup(picker);
        if (inline) owner.addEventListener("submit", event => {
            syncSources();
            if (owner.dataset.collectionError) {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }, true);
        fields.addEventListener("task-editor:scope", syncSources);
        syncSources();
    }

    function syncInlinePlanEditor(container) {
        if (!container) return;
        const windowSelect = container.querySelector("[data-inline-window-type]");
        const endWrap = container.querySelector("[data-inline-window-end]");
        if (windowSelect && endWrap) {
            const isFixed = windowSelect.value === "fixed";
            endWrap.hidden = !isFixed;
            const endInput = endWrap.querySelector('input[name="end_date"]');
            if (endInput) endInput.disabled = !isFixed;
        }

    }

    const inlinePlanBox = document.querySelector("[data-inline-plan-editor]");
    if (inlinePlanBox) {
        syncInlinePlanEditor(inlinePlanBox);
        inlinePlanBox.addEventListener("change", () => syncInlinePlanEditor(inlinePlanBox));
    }

    for (const picker of document.querySelectorAll("[data-vk-cities-endpoint]")) {
        bindVkCityLookup(picker);
    }

    const drawerRoot = document.querySelector("[data-task-drawer-root]");
    if (drawerRoot) {
        const params = new URLSearchParams(window.location.search);
        const hash = window.location.hash;
        const tabs = [...drawerRoot.querySelectorAll('[role="tab"][data-hub-tab-btn]')];
        for (const item of tabs) item.tabIndex = item.getAttribute("aria-selected") === "true" ? 0 : -1;
        drawerRoot.querySelector('[role="tablist"]')?.addEventListener("keydown", event => {
            const i = tabs.indexOf(event.target);
            if (i < 0 || event.altKey || event.metaKey || event.ctrlKey) return;
            const dest = {ArrowRight: (i + 1) % tabs.length, ArrowLeft: (i + tabs.length - 1) % tabs.length,
                Home: 0, End: tabs.length - 1}[event.key];
            if (dest === undefined) return;
            event.preventDefault();
            selectHubTab(drawerRoot, tabs[dest].dataset.hubTabBtn);
            tabs[dest].focus();
        });
        const queryAnchor = ["#task-query-editor", "#task-queries"].includes(hash);
        const limitedQuery = drawerRoot.querySelector("#task-query-editor textarea");
        const planQuery = drawerRoot.querySelector("#task-queries");
        if (queryAnchor && (limitedQuery || planQuery)) {
            selectHubTab(drawerRoot, "edit");
            if (limitedQuery) {
                // Native fragment navigation can reset focus after the first frame, before load.
                const focusQuery = () => requestAnimationFrame(() => {
                    if (window.location.hash !== hash || document.activeElement !== document.body ||
                        document.querySelector("dialog:modal") || !limitedQuery.getClientRects().length) return;
                    limitedQuery.focus();
                });
                if (document.readyState === "complete") focusQuery();
                else window.addEventListener("load", focusQuery, { once: true });
            }
        } else if (["chat", "agent"].includes(params.get("tab")) || hash === "#task-chat") {
            selectHubTab(drawerRoot, "agent");
        } else if (params.get("tab") === "results") {
            selectHubTab(drawerRoot, "results");
        } else if (params.get("tab") === "manage") {
            selectHubTab(drawerRoot, "manage");
        } else if (params.get("edit") === "1" || hash === "#task-editor-summary") {
            selectHubTab(drawerRoot, "edit");
        }
    }

    function renderCollaboratorChips(collabField) {
        if (!collabField) return;
        const container = collabField.querySelector("[data-collaborator-chips]");
        if (!container) return;
        container.replaceChildren();
        const checkedBoxes = collabField.querySelectorAll('input[name="collaborator_ids"]:checked:not(:disabled)');
        checkedBoxes.forEach((box) => {
            const label = box.dataset.memberUsername
                || box.closest("[data-member-option]")?.querySelector("[data-member-name]")?.textContent.trim()
                || box.value;
            const chip = document.createElement("span");
            chip.className = "task-assignee-chip task-assignee-chip--collab";
            chip.dataset.collabChip = box.value;
            const nameEl = document.createElement("span");
            nameEl.className = "task-assignee-chip-name";
            nameEl.textContent = label;
            const removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "task-assignee-chip-remove";
            removeBtn.dataset.collabRemove = box.value;
            removeBtn.setAttribute("aria-label", `Убрать соисполнителя ${label}`);
            removeBtn.title = "Убрать";
            removeBtn.textContent = "×";
            chip.append(nameEl, removeBtn);
            container.append(chip);
        });
    }

    document.addEventListener("change", (event) => {
        if (event.target.matches('input[name="collaborator_ids"]')) {
            renderCollaboratorChips(event.target.closest("[data-collaborators-field]"));
        }
    });

    document.addEventListener("click", (event) => {
        const removeBtn = event.target.closest?.("[data-collab-remove]");
        if (!removeBtn) return;
        const collabField = removeBtn.closest("[data-collaborators-field]");
        if (!collabField) return;
        const uid = removeBtn.dataset.collabRemove;
        const box = collabField.querySelector(`input[name="collaborator_ids"][value="${CSS.escape(uid)}"]`);
        if (!box || !box.checked) return;
        box.checked = false;
        box.dispatchEvent(new Event("input", { bubbles: true }));
        box.dispatchEvent(new Event("change", { bubbles: true }));
        const picker = collabField.querySelector("[data-member-picker]");
        if (picker) picker.dispatchEvent(new Event("members:refresh"));
    });

    function syncCollaboratorsVisibility(visibilityValue) {
        document.querySelectorAll("[data-collaborators-field]").forEach((collabField) => {
            const isPrivate = visibilityValue === "private";
            const hint = collabField.querySelector("[data-collaborators-hint]");
            if (hint) hint.hidden = !isPrivate;
            const assigneesBox = collabField.querySelector("[data-assignees-box]");
            if (assigneesBox) assigneesBox.classList.toggle("is-private", isPrivate);
            collabField.querySelectorAll('input[name="collaborator_ids"]').forEach((box) => {
                box.disabled = isPrivate;
                if (isPrivate) box.checked = false;
            });
            renderCollaboratorChips(collabField);
            const picker = collabField.querySelector("[data-member-picker]");
            if (picker) {
                const trigger = picker.querySelector("[data-popover-trigger]");
                if (trigger) trigger.disabled = isPrivate;
                picker.dispatchEvent(new Event("members:refresh"));
            }
        });
    }

    document.addEventListener("input", async (event) => {
        const hidden = event.target;
        if (hidden?.name === "visibility" && !hidden.closest("[data-pill-field]")) {
            syncCollaboratorsVisibility(hidden.value);
        }
        const picker = hidden?.closest?.("[data-pill-field]");
        if (!picker || !hidden.matches("[data-popover-value]")) return;
        const field = picker.getAttribute("data-pill-field");
        const taskId = picker.getAttribute("data-task-id");
        const value = hidden.value;
        const selectedOption = picker.querySelector(`[data-popover-option="${CSS.escape(value)}"]`);
        const trigger = picker.querySelector("[data-popover-trigger]");
        const labelEl = picker.querySelector("[data-popover-label]");
        const previousLabel = labelEl?.textContent;
        const previousClass = trigger?.className;
        if (labelEl && selectedOption) {
            const displayLabel = selectedOption.getAttribute("data-pill-display") ||
                selectedOption.querySelector("[data-popover-option-label]")?.textContent || value;
            // The shell writes its generic label after dispatching this input event.
            queueMicrotask(() => { labelEl.textContent = displayLabel; });
        }
        if (trigger && field) {
            const prefix = `task-hub-${field}--`;
            Array.from(trigger.classList).forEach((cls) => {
                if (cls.startsWith(prefix)) trigger.classList.remove(cls);
            });
            trigger.classList.add(`${prefix}${value}`);
        }
        const wasDirtyBeforePill = isFormDirty();
        const formInput = document.querySelector(`[data-pill-input="${CSS.escape(field)}"]`);
        const previousValue = formInput?.value;
        if (formInput) formInput.value = value;
        const previousMembers = field === "visibility"
            ? Array.from(document.querySelectorAll('input[name="collaborator_ids"]:checked')) : [];
        if (field === "visibility") syncCollaboratorsVisibility(value);
        // Only what this request saw was saved. Typing during fetch stays dirty.
        const persistedSnapshot = !wasDirtyBeforePill && dirtyForm ? formSnapshot(dirtyForm) : null;
        const csrfInput = document.querySelector('#task-edit input[name="_csrf"], input[name="_csrf"]');
        const versionInput = document.querySelector("[data-task-version-input]");
        const cardRoot = document.querySelector("[data-task-card]");
        const currentVersion = versionInput?.value || cardRoot?.getAttribute("data-task-version") || "";
        if (taskId && csrfInput?.value && currentVersion) {
            const pillTriggers = document.querySelectorAll("[data-pill-field] [data-popover-trigger]");
            pillTriggers.forEach((button) => { button.disabled = true; });
            let errorEl = document.querySelector("[data-pill-error]");
            if (errorEl) errorEl.remove();
            try {
                const body = new URLSearchParams({
                    _csrf: csrfInput.value,
                    field,
                    value,
                    expected_version: currentVersion,
                });
                const res = await fetch(`/web/tasks/${taskId}/field`, { method: "POST", body });
                const data = await res.json();
                if (!res.ok || !data?.ok || !data.version) throw new Error("pill_save_failed");
                if (res.ok && data?.ok && data.version) {
                    document
                        .querySelectorAll('input[name="expected_version"]')
                        .forEach((inp) => (inp.value = String(data.version)));
                    if (cardRoot) cardRoot.setAttribute("data-task-version", String(data.version));
                    if (persistedSnapshot !== null) {
                        initialDirtySnapshot = persistedSnapshot;
                        notifyParentDirty();
                    }
                    modalNeedsRefresh = true;
                    if (window.self !== window.top) {
                        window.parent.postMessage({ type: "task-editor-saved" }, window.location.origin);
                    }
                }
            } catch (_) {
                hidden.value = previousValue || "";
                if (formInput) formInput.value = previousValue || "";
                if (labelEl) labelEl.textContent = previousLabel || "";
                if (trigger) trigger.className = previousClass || "";
                picker.querySelectorAll("[data-popover-option]").forEach((option) => {
                    option.setAttribute("aria-selected", String(option.dataset.popoverOption === previousValue));
                });
                if (field === "visibility") {
                    previousMembers.forEach((box) => { box.checked = true; });
                    syncCollaboratorsVisibility(previousValue);
                }
                notifyParentDirty();
                errorEl = document.createElement("p");
                errorEl.dataset.pillError = "";
                errorEl.setAttribute("role", "alert");
                errorEl.textContent = "Не удалось сохранить изменение. Обновите карточку и повторите.";
                picker.parentElement.append(errorEl);
            } finally {
                pillTriggers.forEach((button) => { button.disabled = false; });
            }
        }
    });

    function formatIsoDate(offsetDays) {
        const d = new Date();
        d.setDate(d.getDate() + offsetDays);
        const y = d.getFullYear();
        const m = String(d.getMonth() + 1).padStart(2, "0");
        const day = String(d.getDate()).padStart(2, "0");
        return `${y}-${m}-${day}`;
    }

    function openEditorUrl(href, titleText, triggerEl) {
        if (!dialog || typeof dialog.showModal !== "function" || !frame) {
            window.location.assign(href);
            return;
        }
        const calendarModal = document.querySelector("[data-calendar-task-dialog][open]");
        if (calendarModal && typeof calendarModal.close === "function") {
            calendarModal.close();
        }
        opener = triggerEl?.closest("[data-source-actions-menu]")?.querySelector("[data-popover-trigger]")
            || triggerEl || document.activeElement;
        setReturnManual("");
        if (heading) {
            heading.textContent = titleText || "Управление задачей";
        }
        const centered = triggerEl?.getAttribute("data-unified-task-editor-variant") === "centered";
        dialog.classList.toggle("task-editor-dialog--centered", centered);
        resetFrameHeight();
        const url = new URL(href, window.location.origin);
        url.searchParams.set("embedded", "1");
        navigateFrame(url);
        openDialogAnimated();
    }

    function toggleTaskRow(row, forceState) {
        if (!row) return;
        const details = row.querySelector("[data-task-row-details]");
        const toggleBtn = row.querySelector("[data-task-row-toggle]");
        if (!details) return;
        const nextExpanded = typeof forceState === "boolean" ? forceState : details.hidden;
        details.hidden = !nextExpanded;
        row.dataset.expanded = nextExpanded ? "true" : "false";
        if (toggleBtn) {
            toggleBtn.setAttribute("aria-expanded", nextExpanded ? "true" : "false");
        }
    }

    document.addEventListener("click", (event) => {
        const tabBtn = event.target.closest("[data-hub-tab-btn]");
        if (tabBtn) {
            if (tabBtn.matches("a") && (event.ctrlKey || event.metaKey || event.shiftKey)) return;
            event.preventDefault();
            selectHubTab(
                tabBtn.closest("[data-task-drawer-root]"),
                tabBtn.getAttribute("data-hub-tab-btn")
            );
            return;
        }

        const tabSwitch = event.target.closest("[data-hub-tab-switch]");
        if (tabSwitch) {
            event.preventDefault();
            selectHubTab(
                tabSwitch.closest("[data-task-drawer-root]"),
                tabSwitch.getAttribute("data-hub-tab-switch"),
                { triggerAssist: tabSwitch.hasAttribute("data-delegate-assist"), target: tabSwitch.dataset.taskContextTarget }
            );
            return;
        }

        const pauseToggle = event.target.closest("[data-pause-toggle]");
        if (pauseToggle) {
            event.preventDefault();
            const pauseCard = document.querySelector("[data-pause-card]");
            if (pauseCard) {
                const nextHidden = !pauseCard.hidden;
                pauseCard.hidden = nextHidden;
                pauseToggle.setAttribute("aria-expanded", nextHidden ? "false" : "true");
                if (!nextHidden) {
                    pauseCard.querySelector("textarea")?.focus();
                }
            }
            return;
        }

        const pauseCancel = event.target.closest("[data-pause-cancel]");
        if (pauseCancel) {
            event.preventDefault();
            const pauseCard = document.querySelector("[data-pause-card]");
            const toggle = document.querySelector("[data-pause-toggle]");
            if (pauseCard) pauseCard.hidden = true;
            if (toggle) toggle.setAttribute("aria-expanded", "false");
            return;
        }

        const quickDateBtn = event.target.closest("[data-quick-date]");
        if (quickDateBtn) {
            event.preventDefault();
            const mode = quickDateBtn.getAttribute("data-quick-date");
            const form = quickDateBtn.closest("form");
            const dateInput = form ? form.querySelector('input[name="due_date"]') : null;
            const timeInput = form ? form.querySelector('input[name="due_time"]') : null;
            if (dateInput) {
                if (mode === "today") {
                    dateInput.value = formatIsoDate(0);
                } else if (mode === "tomorrow") {
                    dateInput.value = formatIsoDate(1);
                } else if (mode === "clear") {
                    dateInput.value = "";
                    if (timeInput) timeInput.value = "";
                }
                dateInput.dispatchEvent(new Event("input", { bubbles: true }));
            }
            return;
        }

        const cancelBtn = event.target.closest("[data-drawer-cancel]");
        if (cancelBtn && window.self !== window.top) {
            try {
                const parentDialog = window.parent?.document?.querySelector("[data-unified-editor-dialog]");
                if (parentDialog && typeof parentDialog.close === "function") {
                    event.preventDefault();
                    window.parent.postMessage({ type: "task-editor-close", refresh: false }, window.location.origin);
                    return;
                }
            } catch (_) {}
        }

        const closeBtn = event.target.closest("[data-drawer-close]");
        if (closeBtn && window.self !== window.top) {
            event.preventDefault();
            requestModalClose(false);
            return;
        }

        const saveAndCloseBtn = event.target.closest("[data-unsaved-save-close]");
        if (saveAndCloseBtn && dirtyForm) {
            event.preventDefault();
            if (unsavedPrompt) unsavedPrompt.hidden = true;
            let closeField = dirtyForm.querySelector('input[name="close_after_save"]');
            if (!closeField) {
                closeField = document.createElement("input");
                closeField.type = "hidden";
                closeField.name = "close_after_save";
                dirtyForm.append(closeField);
            }
            closeField.value = "1";
            const saveBtn = dirtyForm.querySelector("[data-task-save]");
            if (typeof dirtyForm.requestSubmit === "function") {
                dirtyForm.requestSubmit(saveBtn || undefined);
            } else {
                dirtyForm.submit();
            }
            return;
        }

        const discardCloseBtn = event.target.closest("[data-unsaved-discard-close]");
        if (discardCloseBtn) {
            event.preventDefault();
            if (unsavedPrompt) unsavedPrompt.hidden = true;
            requestModalClose(true);
            return;
        }

        const stayBtn = event.target.closest("[data-unsaved-stay]");
        if (stayBtn && unsavedPrompt) {
            event.preventDefault();
            unsavedPrompt.hidden = true;
            return;
        }

        const menuCommand = event.target.closest("[data-task-menu-command]");
        if (menuCommand) {
            const popover = menuCommand.closest("[data-shell-popover]");
            if (popover) {
                popover.querySelector(".shell-popover-panel").hidden = true;
                popover.querySelector("[data-popover-trigger]").setAttribute("aria-expanded", "false");
            }
        }
        const quickOption = event.target.closest("[data-task-quick-cmd]");
        if (quickOption) {
            const cmd = quickOption.getAttribute("data-task-quick-cmd");
            const row = quickOption.closest("[data-task-row]");
            if (cmd === "edit") {
                const editHref = quickOption.getAttribute("data-task-edit-href");
                const editTitle = quickOption.getAttribute("data-task-edit-title");
                if (editHref) {
                    openEditorUrl(editHref, editTitle, quickOption);
                }
                return;
            }
            if (cmd === "run") {
                const runForm = row?.querySelector("[data-task-run-form]");
                if (runForm) {
                    if (typeof runForm.requestSubmit === "function") runForm.requestSubmit();
                    else runForm.submit();
                    return;
                }
                const runEditor = row?.querySelector("[data-task-run-editor]");
                if (runEditor) openEditorUrl(runEditor.href, runEditor.dataset.unifiedTaskTitle, quickOption);
                return;
            }
            if (row && cmd) {
                const form = row.querySelector("[data-task-quick-form]");
                const opInput = form ? form.querySelector('input[name="operation"]') : null;
                if (form && opInput) {
                    opInput.value = cmd;
                    if (typeof form.requestSubmit === "function") {
                        form.requestSubmit();
                    } else {
                        form.submit();
                    }
                }
            }
            return;
        }

        const filtersToggle = event.target.closest("[data-task-filters-toggle]");
        if (filtersToggle) {
            event.preventDefault();
            const panelId = filtersToggle.getAttribute("aria-controls");
            const panel = panelId ? document.getElementById(panelId) : null;
            if (!panel) return;
            const willOpen = !panel.classList.contains("is-open");
            const reducedMotion =
                typeof window.matchMedia === "function" &&
                window.matchMedia("(prefers-reduced-motion: reduce)").matches;
            filtersToggle.setAttribute("aria-expanded", willOpen ? "true" : "false");
            if (willOpen) {
                panel.classList.add("is-open");
                if (reducedMotion) {
                    panel.classList.add("is-settled");
                } else {
                    const onOpenEnd = (e) => {
                        if (e.target !== panel || e.propertyName !== "grid-template-rows") return;
                        panel.removeEventListener("transitionend", onOpenEnd);
                        if (panel.classList.contains("is-open")) panel.classList.add("is-settled");
                    };
                    panel.addEventListener("transitionend", onOpenEnd);
                }
            } else {
                panel.classList.remove("is-settled");
                void panel.offsetHeight;
                panel.classList.remove("is-open");
            }
            return;
        }

        const toggleBtn = event.target.closest("[data-task-row-toggle]");
        if (toggleBtn) {
            event.preventDefault();
            toggleTaskRow(toggleBtn.closest("[data-task-row]"));
            return;
        }

        const link = event.target.closest("a[data-unified-task-editor]");
        if (link) {
            if (
                event.defaultPrevented ||
                event.button !== 0 ||
                event.ctrlKey ||
                event.metaKey ||
                event.shiftKey ||
                event.altKey
            ) {
                return;
            }
            event.preventDefault();
            openEditorUrl(
                link.href,
                link.getAttribute("data-unified-task-title") || link.textContent.trim(),
                link
            );
            return;
        }

        const row = event.target.closest("[data-task-row]");
        if (
            row &&
            !event.target.closest(
                "a, button, form, input, select, textarea, label, [data-shell-popover], [role='listbox']"
            )
        ) {
            const selection = window.getSelection ? String(window.getSelection()) : "";
            if (!selection) {
                toggleTaskRow(row);
            }
        }
    });

    const sandbox = document.querySelector("[data-vk-sandbox]");
    sandbox?.querySelector("[data-sandbox-handoff]")?.addEventListener("submit", (event) => {
        if (!dialog || !frame || typeof dialog.showModal !== "function") return;
        event.preventDefault();
        const url = new URL(event.target.action);
        url.search = new URLSearchParams(new FormData(event.target));
        openEditorUrl(url.href, "Новая задача", event.submitter);
    });

    document.addEventListener("task-editor:open", (event) => {
        const detail = event?.detail || {};
        if (detail.href) {
            openEditorUrl(detail.href, detail.title || "Управление задачей", detail.trigger || null);
        }
    });

    if (dialog && frame) {
        window.addEventListener("resize", fitCenteredFrame);
        const navigation = document.querySelector(".shell-sidebar");
        function syncNavigationEdge() {
            const edge = navigation?.getBoundingClientRect().right || 0;
            dialog.style.setProperty("--task-navigation-edge", `${Math.max(0, edge)}px`);
        }
        const navigationResize = new ResizeObserver(syncNavigationEdge);
        function setInstructionsOpen(open) {
            dialog.classList.toggle("has-task-instructions", open);
            navigationResize.disconnect();
            if (open) {
                syncNavigationEdge();
                if (navigation) navigationResize.observe(navigation);
            }
        }
        dialog.addEventListener("cancel", (event) => {
            if (dialog.classList.contains("has-task-instructions")) {
                event.preventDefault();
                frame.contentWindow?.postMessage({ type: "task-editor-hide-instructions" }, window.location.origin);
            } else if (iframeDirty && frame.contentWindow) {
                event.preventDefault();
                frame.contentWindow.postMessage({ type: "task-editor-show-unsaved" }, window.location.origin);
            } else if (!isCenteredDialog() && !prefersReducedMotion()) {
                event.preventDefault();
                closeDialogAnimated();
            }
        });

        if (dialogCloseBtn) {
            dialogCloseBtn.addEventListener("click", (event) => {
                if (iframeDirty && frame.contentWindow) {
                    event.preventDefault();
                    frame.contentWindow.postMessage({ type: "task-editor-show-unsaved" }, window.location.origin);
                } else if (!isCenteredDialog() && !prefersReducedMotion()) {
                    event.preventDefault();
                    closeDialogAnimated();
                }
            });
        }

        if (returnManualBtn) {
            returnManualBtn.addEventListener("click", () => {
                if (!returnManualHref) return;
                const url = new URL(returnManualHref, window.location.origin);
                url.searchParams.set("embedded", "1");
                setReturnManual("");
                navigateFrame(url);
            });
        }

        window.addEventListener("message", (event) => {
            if (event.origin !== window.location.origin || !dialog.open || isClosing ||
                event.source !== frame.contentWindow || (previousFrameDocument && frame.contentDocument === previousFrameDocument)) {
                return;
            }
            if (event.data?.type === "task-editor-instructions") {
                setInstructionsOpen(event.data.open === true);
            } else if (event.data?.type === "task-editor-dirty") {
                iframeDirty = Boolean(event.data.dirty);
            } else if (event.data?.type === "task-editor-saved") {
                iframeDirty = false;
                needsParentRefresh = true;
                if (sandbox) closeDialogAnimated();
            } else if (event.data?.type === "task-editor-title" && heading && typeof event.data.title === "string") {
                heading.textContent = event.data.title;
            } else if (event.data?.type === "task-editor-close") {
                needsParentRefresh = Boolean(event.data.refresh || needsParentRefresh);
                iframeDirty = false;
                closeDialogAnimated();
            } else if (event.data?.type === "task-editor-mode") {
                if (event.data.mode === "agent" && event.data.manualHref) {
                    setReturnManual(event.data.manualHref);
                } else {
                    setReturnManual("");
                }
            }
        });

        frame.addEventListener("load", () => {
            if (!dialog.open || isClosing || !frame.hasAttribute("src")) return;
            const doc = frame.contentDocument;
            // Opening after close can overlap the queued load for the blank or replaced document.
            if (doc && (doc === previousFrameDocument || doc.URL === "about:blank")) return;
            previousFrameDocument = null;
            watchCenteredFrame();
            setDialogLoading(false);
            // The child's initial dirty message may arrive before iframe load.
            iframeDirty = Boolean(doc?.querySelector("form[data-retry-draft]"));
            setInstructionsOpen(Boolean(frame.contentDocument?.querySelector(".task-workspace-grid.has-open-sidebar")));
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
                url.searchParams.get("embedded") !== "1"
            ) {
                window.location.assign(url.href);
            }
        });

        dialog.addEventListener("close", () => {
            if (dialog.open) return; // Ignore a queued close event from an earlier opening.
            clearCloseTransition();
            isClosing = false;
            dialog.classList.remove("is-open", "is-closing");
            setInstructionsOpen(false);
            setReturnManual("");
            setDialogLoading(false);
            previousFrameDocument = null;
            resetFrameHeight();
            iframeDirty = false;
            frame.removeAttribute("src");
            if (needsParentRefresh) {
                needsParentRefresh = false;
                // Never replay a sandbox query or replace the wizard behind a nested source dialog.
                if (sandbox) {
                    if (window.self !== window.top) {
                        window.parent.postMessage({ type: "task-editor-saved" }, window.location.origin);
                    }
                } else if (!document.querySelector("#source-detail-dialog[open], #sources-dialog[open]")) {
                    window.location.reload();
                    return;
                }
            }
            opener?.focus();
        });
    }
})();
