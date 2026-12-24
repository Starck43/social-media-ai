(() => {
    for (const form of document.querySelectorAll("[data-task-editor]")) {
        const panels = Array.from(form.querySelectorAll("[data-task-step]"));
        const controls = form.querySelector("[data-task-step-controls]");
        const summary = form.querySelector("[data-task-summary]");
        const field = (name) => form.elements.namedItem(name);
        const value = (name) => field(name)?.value || "";
        const date = field("due_date");
        const time = field("due_time");
        const assignee = field("assignee_id");
        const sourceChoices = Array.from(form.querySelectorAll("[data-source-platform]"));

        const stepper = form.querySelector("[data-wizard-stepper]");
        const mainHint = form.querySelector("[data-main-hint]");
        const draftStatus = form.closest(".task-editor")?.querySelector("[data-draft-status]");
        const draftBar = form.closest(".task-editor")?.querySelector("[data-draft-bar]");
        const draftEndpoint = form.dataset.draftEndpoint || "";
        // Explicit source launches must neither restore nor overwrite a separate new-task draft.
        const sourceLaunch = !form.dataset.taskId && form.querySelector('input[name="source_ids"]:checked');
        const draftStorageKey = `task-wizard-draft:${form.dataset.taskId || "new"}`;
        const WIZARD_STEPS = new Set(["type", "web", "mail", "crm", "work", "platform", "sources", "period", "scenario", "schedule"]);
        const DRAFT_FIELDS = [
            "web_mode", "web_query", "web_urls", "web_max_results", "web_fetch_top_n",
            "web_max_bytes", "web_timeout_seconds", "web_save_evidence",
            "web_data_boundary", "web_scenario_id", "web_target_brands", "web_target_competitors", "web_target_hashtags", "web_target_influencer_names", "web_target_keywords_list", "web_target_topic_list", "web_result_hint",
            "work_scope", "work_status", "work_query", "work_max_items",
            "task_type", "platform", "platforms", "source_ids", "source_types", "usernames",
            "queries", "queries_match", "city", "city_id", "search_everywhere",
            "window_type", "start_date", "end_date",
            "scenario_id", "collection_details_present", "collection_content_types", "collection_engagement_types",
            "schedule_type", "schedule_time", "schedule_cron",
            "cron_expr", "schedule_timezone", "digest_period",
        ];

        function selectedPlatforms() {
            const boxes = Array.from(form.querySelectorAll('input[name="platforms"]:checked'));
            if (boxes.length) return boxes.map((input) => input.value);
            const radio = form.querySelector('input[name="platform"]:checked');
            return radio ? [radio.value] : [];
        }
        let active = "main";
        let draftTimer = null;
        let draftController = null;
        let hasUserInteracted = false;

        function setDraftStatus(text) {
            if (!draftStatus) return;
            draftStatus.textContent = text;
            draftStatus.hidden = !text;
            if (draftBar) draftBar.hidden = !text;
        }

        function serializeWizardDraft() {
            const payload = {};
            const data = new FormData(form);
            for (const key of DRAFT_FIELDS) {
                if (
                    key === "source_ids" ||
                    key === "source_types" ||
                    key === "platforms" ||
                    key === "collection_content_types" ||
                    key === "collection_engagement_types"
                ) {
                    const list = data.getAll(key).map(String);
                    if (list.length) payload[key] = list;
                } else if (data.has(key)) {
                    payload[key] = String(data.get(key) || "");
                }
            }
            return payload;
        }

        function saveSessionDraft() {
            if (sourceLaunch) return;
            try {
                window.sessionStorage.setItem(draftStorageKey, JSON.stringify(serializeWizardDraft()));
            } catch (_) {
                // Ignore storage quota or private mode restrictions.
            }
        }

        function clearSessionDraft() {
            if (sourceLaunch) return;
            try {
                window.sessionStorage.removeItem(draftStorageKey);
            } catch (_) {
                // Ignore storage errors.
            }
        }

        function restoreSessionDraft() {
            // Existing tasks rely on authoritative server-side drafts; sessionStorage only assists /web/tasks/new.
            if (form.dataset.taskId || sourceLaunch) return;
            if (form.dataset.prefilledScenario) {
                syncCollectionDetailsFromScenario(form.dataset.prefilledScenario);
                saveSessionDraft();
                return;
            }
            if (form.closest(".task-editor")?.querySelector(".task-editor-error, .task-editor-notice")) return;
            let parsed = null;
            try {
                const raw = window.sessionStorage.getItem(draftStorageKey);
                if (!raw) return;
                parsed = JSON.parse(raw);
            } catch (_) {
                return;
            }
            if (!parsed || typeof parsed !== "object") return;
            for (const key of DRAFT_FIELDS) {
                if (!(key in parsed)) continue;
                const val = parsed[key];
                if (
                    key === "source_ids" ||
                    key === "source_types" ||
                    key === "platforms" ||
                    key === "collection_content_types" ||
                    key === "collection_engagement_types"
                ) {
                    const wanted = new Set(Array.isArray(val) ? val.map(String) : (val ? [String(val)] : []));
                    form.querySelectorAll(`input[name="${key}"]`).forEach((input) => {
                        input.checked = wanted.has(String(input.value));
                    });
                    continue;
                }
                const radios = form.querySelectorAll(`input[type="radio"][name="${key}"]`);
                if (radios.length) {
                    radios.forEach((radio) => {
                        radio.checked = radio.value === String(val);
                    });
                    continue;
                }
                const ctrl = field(key);
                if (key === "search_everywhere" && ctrl) {
                    ctrl.checked = val === "yes";
                    continue;
                }
                if (ctrl && typeof val === "string" && "value" in ctrl) {
                    ctrl.value = val;
                    const picker = ctrl.closest?.("[data-popover-select]");
                    if (picker) {
                        for (const item of picker.querySelectorAll("[data-popover-option]")) {
                            const active = item.dataset.popoverOption === val;
                            item.setAttribute("aria-selected", String(active));
                            if (active) picker.querySelector("[data-popover-label]").textContent =
                                item.querySelector("[data-popover-option-label], span").textContent;
                        }
                    }
                }
            }
        }

        async function saveServerDraft() {
            saveSessionDraft();
            if (!draftEndpoint) return;
            draftController?.abort();
            const controller = new AbortController();
            draftController = controller;
            const payload = new FormData(form);
            payload.delete("pay_with_own_account");
            payload.delete("intent");
            payload.delete("confirmation");
            try {
                const response = await fetch(draftEndpoint, {
                    method: "POST",
                    body: payload,
                    signal: controller.signal,
                    headers: { Accept: "application/json" },
                });
                if (!controller.signal.aborted && response.ok) {
                    setDraftStatus("Черновик сохранён");
                }
            } catch (_) {
                // Keep quiet on offline/abort so navigation stays uninterrupted.
            }
        }

        function scheduleDraftSave(immediate = false) {
            if (!hasUserInteracted && !immediate) return;
            clearTimeout(draftTimer);
            if (immediate) {
                saveServerDraft();
                return;
            }
            draftTimer = setTimeout(saveServerDraft, 650);
        }

        function wizardStepSequence() {
            const type = value("task_type") || "manual";
            if (type === "manual") {
                return [{ id: "type", label: "Тип задачи" }];
            }
            if (type === "web") {
                return [{id: "type", label: "Тип задачи"}, {id: "web", label: "Веб-исследование"},
                    {id: "schedule", label: "Расписание"}];
            }
            if (type === "mail") {
                return [
                    { id: "type", label: "Тип задачи" },
                    { id: "mail", label: "Почта и переписка" },
                ];
            }
            if (type === "crm") {
                return [
                    { id: "type", label: "Тип задачи" },
                    { id: "crm", label: "CRM" },
                    { id: "schedule", label: "Расписание" },
                ];
            }
            if (type === "work") {
                return [
                    { id: "type", label: "Тип задачи" },
                    { id: "work", label: "Задачи и календарь" },
                    { id: "schedule", label: "Расписание" },
                ];
            }
            return [
                { id: "type", label: "Тип задачи" },
                { id: "platform", label: "Платформа" },
                { id: "sources", label: "Источники" },
                { id: "period", label: "Период" },
                { id: "scenario", label: "Сценарий" },
                { id: "schedule", label: "Расписание" },
            ];
        }

        function renderStepper() {
            if (!stepper) return;
            const steps = wizardStepSequence();
            if (!WIZARD_STEPS.has(active) || steps.length <= 1) {
                stepper.hidden = true;
                return;
            }
            const currentIdx = steps.findIndex((item) => item.id === active);
            stepper.hidden = false;
            stepper.replaceChildren();
            steps.forEach((item, idx) => {
                if (idx > 0) {
                    const sep = document.createElement("span");
                    sep.className = "task-wizard-sep";
                    sep.setAttribute("aria-hidden", "true");
                    sep.textContent = "›";
                    stepper.append(sep);
                }
                const hasPanel = panels.some((panel) => panel.dataset.taskStep === item.id);
                const isDone = currentIdx > idx && hasPanel;
                const el = document.createElement(isDone ? "button" : "span");
                if (isDone) {
                    el.type = "button";
                    el.dataset.taskGo = item.id;
                }
                el.className = "task-wizard-step " + (idx === currentIdx ? "is-active" : isDone ? "is-done" : "is-upcoming");
                if (idx === currentIdx) el.setAttribute("aria-current", "step");
                const num = document.createElement("span");
                num.className = "task-wizard-step-num";
                num.textContent = String(idx + 1);
                const label = document.createElement("span");
                label.textContent = item.label;
                el.append(num, label);
                stepper.append(el);
            });
        }

        function updateChoices() {
            const calendarConnectors = form.querySelector("[data-work-calendar-connectors]");
            if (calendarConnectors) calendarConnectors.hidden = value("work_scope") !== "calendar";
            const platforms = selectedPlatforms();
            const platform = platforms[0] || "";
            // The source dialog is filtered by the platform the operator just
            // chose, not by the server-rendered default.
            const sourcesDialog = form.querySelector("[data-sources-dialog-open]");
            if (sourcesDialog && platform) {
                const dialogUrl = new URL(sourcesDialog.dataset.sourcesDialogUrl, window.location.origin);
                dialogUrl.searchParams.set("platform", platform);
                sourcesDialog.dataset.sourcesDialogUrl = dialogUrl.pathname + dialogUrl.search;
            }
            const sourcesHeading = form.querySelector("[data-sources-heading]");
            if (sourcesHeading) {
                if (platforms.length > 1) {
                    sourcesHeading.textContent = "Источники выбранных платформ";
                } else if (platform === "vk") {
                    sourcesHeading.textContent = "Источники и поиск ВКонтакте";
                } else if (platform === "telegram") {
                    sourcesHeading.textContent = "Источники и поиск Telegram";
                } else if (platform === "max") {
                    sourcesHeading.textContent = "Источники MAX";
                } else {
                    sourcesHeading.textContent = "Источники и параметры сбора";
                }
            }
            const tgBox = form.querySelector("[data-telegram-discovery]");
            if (tgBox) {
                tgBox.hidden = !platforms.includes("telegram");
            }
            const windowType = value("window_type") || "since";
            const windowFields = form.querySelector("[data-window-fields]");
            if (windowFields) windowFields.hidden = false;
            const endField = form.querySelector("[data-window-end-field]");
            if (endField) {
                endField.hidden = windowType !== "fixed";
                const endInput = endField.querySelector("input");
                if (endInput) endInput.disabled = windowType !== "fixed";
            }
            const save = form.querySelector("[data-task-save]");
            if (save) save.value = ["social", "mail", "web", "crm", "work"].includes(value("task_type")) ? "publish" : "save";
            const schedule = form.querySelector("[data-schedule-fields]");
            if (!schedule) return;
            const legacyTime = schedule.querySelector("[data-schedule-time]");
            const legacyCron = schedule.querySelector("[data-schedule-cron]");
            if (legacyTime || legacyCron) {
                const scheduleType = value("schedule_type");
                schedule.hidden = scheduleType === "once";
                if (legacyTime) legacyTime.hidden = scheduleType === "cron";
                if (legacyCron) legacyCron.hidden = scheduleType !== "cron";
            } else {
                schedule.hidden = false;
            }
            const isSocialTask = value("task_type") === "social";
            const socialOnlyOpt = form.querySelector('select[name="scenario_id"] option[data-social-only-option]');
            if (socialOnlyOpt) {
                socialOnlyOpt.hidden = !isSocialTask;
                socialOnlyOpt.disabled = !isSocialTask;
            }
            const isWeb = ["web", "crm", "work"].includes(value("task_type"));
            for (const box of form.querySelectorAll("[data-digest-field], [data-digest-note]")) box.hidden = isWeb;
            const digestInput = field("digest_period");
            if (digestInput && isWeb) digestInput.value = "no";
            const webMode = value("web_mode") || "global";
            for (const box of form.querySelectorAll("[data-web-query]")) box.hidden = webMode === "urls";
            for (const box of form.querySelectorAll("[data-web-urls]")) box.hidden = ["global", "query","exa"].includes(webMode);
            const scenario = Boolean(value("scenario_id"));
            const noScenarioNote = form.querySelector("[data-no-scenario-note]");
            if (noScenarioNote) noScenarioNote.hidden = scenario;
            const payer = form.querySelector("[data-analysis-only]");
            if (payer) payer.hidden = !scenario;
            const payerInput = field("pay_with_own_account");
            if (payerInput) payerInput.disabled = !scenario;

        }

        function showStep(step, focus = true) {
            const previous = active;
            active = panels.some((panel) => panel.dataset.taskStep === step) ? step : "main";
            for (const panel of panels) {
                panel.hidden = panel.dataset.taskStep !== active && !(panel.dataset.taskStep === "options" &&
                    ["timing", "people"].includes(active));
            }
            const details = [];
            if (date?.value) {
                const [year, month, day] = date.value.split("-");
                details.push([day, month, year].join(".") + (time.value ? " " + time.value : ""));
            }
            if (assignee?.value) details.push(assignee.selectedOptions[0].label);
            const platforms = selectedPlatforms();
            if (value("task_type") === "social" && platforms.length) {
                details.push("Мониторинг соцсетей");
                const selected = sourceChoices.filter((choice) =>
                    platforms.includes(choice.dataset.sourcePlatform) && choice.querySelector("input")?.checked
                );
                const name = selected[0]?.querySelector(".task-editor-source-name")?.textContent.trim();
                if (name) details.push(selected.length === 1 ? name : `${name} и ещё ${selected.length - 1}`);
            }
            if (value("task_type") === "web") details.push("Веб-исследование");
            if (value("task_type") === "mail") details.push("Почта и переписка");
            if (value("task_type") === "crm") details.push("Работа с CRM");
            if (value("task_type") === "work") details.push("Задачи и календарь");
            summary.textContent = details.join(" · ");
            summary.hidden = !details.length;
            if (mainHint) mainHint.hidden = active !== "main";
            updateChoices();
            renderStepper();
            if (WIZARD_STEPS.has(previous) && previous !== active && hasUserInteracted) {
                scheduleDraftSave(true);
            }
            if (focus) {
                const target = active === "main"
                    ? controls.querySelector('[data-task-go="' + previous + '"]') || field("title")
                    : panels.find((panel) => panel.dataset.taskStep === active)?.querySelector("h2");
                target?.focus();
            }
        }

        function validateDeadline() {
            if (!time) return true;
            time.setCustomValidity(time.value && !date.value ? "Укажите дату или уберите время." : "");
            return time.reportValidity();
        }

        function validateSelection() {
            const platforms = selectedPlatforms();
            if (active === "platform" && !platforms.length) {
                const first = form.querySelector('input[name="platforms"], input[name="platform"]');
                if (first) {
                    first.setCustomValidity("Выберите хотя бы одну платформу.");
                    first.reportValidity();
                }
                return false;
            }
            if (active === "sources") {
                const visibleSourceInputs = sourceChoices
                    .map((choice) => choice.querySelector("input"))
                    .filter((input) => input && !input.disabled);
                const hasSelectedSource = visibleSourceInputs.some((input) => input.checked);
                const hasUsernames = Boolean(value("usernames").trim());
                const hasQueries = Boolean(value("queries").trim());
                const hasDiscoveryPlatform = platforms.includes("vk") || platforms.includes("telegram");
                if (hasDiscoveryPlatform) {
                    if (!hasQueries && (form.querySelector('[name="search_everywhere"]:checked:enabled') ||
                        form.querySelector('[data-query-anchor="yes"] input:checked:enabled'))) {
                        const phrases = field("queries");
                        phrases.setCustomValidity(
                            platforms.includes("telegram") && !platforms.includes("vk")
                                ? "Введите фразу для поиска в Telegram."
                                : "Введите фразу для поиска ВКонтакте."
                        );
                        phrases.reportValidity();
                        return false;
                    }
                    if (!hasSelectedSource && !hasUsernames && !hasQueries) {
                        const anchor = visibleSourceInputs[0] || field("usernames") || field("queries");
                        if (anchor) {
                            anchor.setCustomValidity("Выберите хотя бы один источник, укажите username или введите поисковые фразы.");
                            anchor.reportValidity();
                        }
                        return false;
                    }
                } else if (!hasSelectedSource && !hasUsernames) {
                    const anchor = visibleSourceInputs[0] || field("usernames");
                    if (anchor) {
                        anchor.setCustomValidity("Выберите хотя бы один источник или укажите username.");
                        anchor.reportValidity();
                    }
                    return false;
                }
            }
            if (active === "period") {
                const windowType = value("window_type") || "since";
                const startInput = field("start_date");
                const endInput = field("end_date");
                if (startInput) startInput.setCustomValidity("");
                if (endInput) endInput.setCustomValidity("");
                if (startInput && !startInput.value) {
                    startInput.setCustomValidity("Укажите дату начала сбора.");
                    startInput.reportValidity();
                    return false;
                }
                if (windowType === "fixed" && endInput) {
                    if (!endInput.value) {
                        endInput.setCustomValidity("Укажите дату окончания периода.");
                        endInput.reportValidity();
                        return false;
                    }
                    if (startInput?.value && endInput.value < startInput.value) {
                        endInput.setCustomValidity("Дата окончания не может быть раньше даты начала.");
                        endInput.reportValidity();
                        return false;
                    }
                }
            }
            return true;
        }

        controls.hidden = false;
        for (const back of form.querySelectorAll(".task-editor-back")) back.hidden = false;

        form.addEventListener("click", (event) => {
            const button = event.target.closest("[data-task-go]");
            if (!button) return;
            if (button.hasAttribute("data-task-done") && active === "timing" && !validateDeadline()) return;
            if (button.hasAttribute("data-task-next") && !validateSelection()) return;
            let target = button.dataset.taskGo;
            if (active === "type" && button.hasAttribute("data-task-next")) {
                target = {manual: "main", mail: "mail", web: "web", crm: "crm", work: "work", social: "platform"}[value("task_type")] || "main";
            }
            if (active === "type" && target === "main" && !form.querySelector("#create-title") && form.dataset.taskReturnCard) {
                window.location.assign(form.dataset.taskReturnCard);
                return;
            }
            if (active === "schedule" && value("task_type") === "mail" && !button.hasAttribute("data-task-next")) {
                target = "mail";
            }
            if (active === "schedule" && value("task_type") === "web" && !button.hasAttribute("data-task-next")) {
                target = "web";
            }
            if (active === "schedule" && value("task_type") === "crm" && !button.hasAttribute("data-task-next")) {
                target = "crm";
            }
            if (active === "schedule" && value("task_type") === "work" && !button.hasAttribute("data-task-next")) {
                target = "work";
            }
            if (active === "review" && !button.hasAttribute("data-task-next") && button.classList.contains("task-editor-back")) {
                target = value("task_type") === "mail" ? "mail" : "schedule";
            }
            hasUserInteracted = true;
            showStep(target);
        });
        form.addEventListener("change", (event) => {
            const name = event.target.name;
            if (name === "task_type") {
                for (const choice of sourceChoices) choice.querySelector("input").checked = false;
            }
            for (const input of form.querySelectorAll('input[name="platforms"], input[name="platform"], input[name="source_ids"], input[name="source_types"], textarea[name="usernames"], textarea[name="queries"], input[name="start_date"], input[name="end_date"]')) {
                input.setCustomValidity("");
            }
            updateChoices();
            renderStepper();
            if (WIZARD_STEPS.has(active)) {
                hasUserInteracted = true;
                scheduleDraftSave(false);
            }
        });
        function syncCollectionDetailsFromScenario(scenarioId) {
            const box = form.querySelector("[data-collection-details-box]");
            if (!box) return;
            let defaultsMap = {};
            try {
                defaultsMap = JSON.parse(box.dataset.scenarioDefaults || "{}");
            } catch (_) {
                defaultsMap = {};
            }
            const defaults = defaultsMap[String(scenarioId || "")] || {};
            const commentsBox = box.querySelector('input[name="collection_content_types"][value="comments"]');
            const likesBox = box.querySelector('input[name="collection_engagement_types"][value="likes"]');
            const repostsBox = box.querySelector('input[name="collection_engagement_types"][value="reposts"]');
            if (commentsBox) commentsBox.checked = Boolean(defaults.comments);
            if (likesBox) likesBox.checked = Boolean(defaults.likes);
            if (repostsBox) repostsBox.checked = Boolean(defaults.reposts);
        }

        form.addEventListener("input", (event) => {
            if (event.target?.name === "scenario_id") {
                syncCollectionDetailsFromScenario(event.target.value);
                updateChoices();
            }
            if (WIZARD_STEPS.has(active)) {
                hasUserInteracted = true;
                scheduleDraftSave(false);
            }
        });
        form.addEventListener("keydown", (event) => {
            if (event.key === "Enter" && active === "main" && event.target === field("title")) {
                const save = form.querySelector("[data-task-save]");
                if (save) {
                    event.preventDefault();
                    form.requestSubmit(save);
                }
                return;
            }
            if (event.key === "Enter" && active !== "main" && event.target.tagName === "INPUT") {
                event.preventDefault();
            }
        });
        form.addEventListener("invalid", (event) => {
            showStep(event.target.closest("[data-task-step]")?.dataset.taskStep || "main", false);
        }, true);
        // Native navigation serializes only successful controls. Lock repeat
        // submits immediately, but never disable the button before intent=publish
        // has entered the POST. Draft FormData snapshots have no submitter.
        let webPublish = null;
        form.addEventListener("formdata", ({formData}) => {
            if (!webPublish || webPublish.event.defaultPrevented || webPublish.label ||
                formData.get("intent") !== "publish") return;
            const button = webPublish.event.submitter;
            webPublish.label = button.querySelector("span") || button;
            webPublish.text = webPublish.label.textContent;
            button.disabled = true;
            button.setAttribute("aria-busy", "true");
            webPublish.label.textContent = "Сохранение…";
        });
        function releaseWebPublish() {
            if (webPublish?.label) {
                const button = webPublish.event.submitter;
                webPublish.label.textContent = webPublish.text;
                button.removeAttribute("aria-busy");
                button.disabled = false;
            }
            webPublish = null;
        }
        // A 422 renders a new document. Restore this one on cancellation or back.
        window.addEventListener("pageshow", releaseWebPublish);
        window.navigation?.addEventListener("navigateerror", releaseWebPublish);
        form.addEventListener("submit", async (event) => {
            if (webPublish && !webPublish.event.defaultPrevented) {
                event.preventDefault();
                return;
            }
            if (event.submitter?.value === "delegate") {
                event.preventDefault();
                if (time?.value && !date.value) {
                    showStep("timing");
                    validateDeadline();
                    return;
                }
                const error = form.querySelector("[data-assist-error]");
                const button = event.submitter;
                if (form.dataset.assisting === "yes") return;
                form.dataset.assisting = "yes";
                button.disabled = true;
                error.hidden = true;
                const data = new FormData(form);
                data.set("intent", "delegate");
                try {
                    const response = await fetch(form.action, {method: "POST", body: data,
                        headers: {Accept: "application/json"}});
                    if (!(response.headers.get("content-type") || "").includes("application/json")) {
                        throw new Error("Не удалось передать задачу агенту. Проверьте поля и доступ к чату; введённые данные сохранены в форме.");
                    }
                    const result = await response.json();
                    if (result.task_id && result.manual_href) {
                        form.action = result.manual_href;
                        form.dataset.taskId = String(result.task_id);
                        let version = field("expected_version");
                        if (!version) {
                            version = document.createElement("input");
                            version.type = "hidden";
                            version.name = "expected_version";
                            form.append(version);
                        }
                        version.value = result.version;
                    }
                    if (!response.ok || !result.chat_href || !result.manual_href) {
                        throw new Error(result.error || "Не удалось открыть разговор. Проверьте поля и доступ к чату.");
                    }
                    const panel = form.parentElement.querySelector("[data-editor-agent]");
                    const frame = panel.querySelector("[data-editor-chat]");
                    const agentBar = panel.querySelector("[data-agent-bar]");
                    const returnManualLink = panel.querySelector("[data-return-manual]");
                    const savedTaskLink = panel.querySelector("[data-saved-task]");
                    const returnEditLink = panel.querySelector("[data-agent-return-edit]");
                    const agentCloseBtn = panel.querySelector("[data-agent-close]");
                    const agentRunLink = panel.querySelector("[data-agent-run-task]");
                    if (returnManualLink) {
                        returnManualLink.href = result.manual_href;
                    }
                    if (savedTaskLink) {
                        savedTaskLink.href = result.card_href;
                        savedTaskLink.hidden = panel.dataset.editingTask !== "1";
                    }
                    if (agentBar && window.self !== window.top && panel.dataset.editingTask !== "1") {
                        agentBar.hidden = true;
                    }
                    if (window.self !== window.top) {
                        window.parent.postMessage(
                            {type: "task-editor-mode", mode: "agent", manualHref: result.manual_href},
                            window.location.origin
                        );
                    }
                    let sentPrompt = false;
                    frame.addEventListener("load", () => {
                        let chatUrl;
                        try { chatUrl = new URL(frame.contentWindow.location.href); } catch (_) { chatUrl = null; }
                        if (chatUrl && chatUrl.origin === window.location.origin && chatUrl.searchParams.get("embedded") !== "1") {
                            (window.top || window).location.assign(chatUrl.href);
                            return;
                        }
                        if (!sentPrompt && result.prompt) {
                            sentPrompt = true;
                            frame.contentWindow.postMessage({type: "task-editor-prompt", text: result.prompt}, window.location.origin);
                        }
                    });
                    window.addEventListener("message", (chatEvent) => {
                        if (chatEvent.origin !== window.location.origin || chatEvent.source !== frame.contentWindow) return;
                        if (chatEvent.data?.type === "task-chat-saved" && savedTaskLink) {
                            const baseHref = (typeof chatEvent.data.href === "string" && /^\/(?:web\/)?tasks\/\d+$/.test(chatEvent.data.href))
                                ? chatEvent.data.href
                                : savedTaskLink.href;
                            savedTaskLink.href = baseHref;
                            savedTaskLink.hidden = false;
                            if (returnEditLink && baseHref) {
                                returnEditLink.href = `${baseHref}?edit=1#task-editor-summary`;
                                returnEditLink.hidden = false;
                            }
                            if (agentCloseBtn) agentCloseBtn.hidden = false;
                            if (agentRunLink && baseHref) {
                                agentRunLink.href = `${baseHref}?tab=manage&setup_saved=1`;
                                agentRunLink.hidden = false;
                            }
                            if (agentBar) agentBar.hidden = false;
                            if (window.self !== window.top) {
                                window.parent.postMessage({type: "task-editor-saved"}, window.location.origin);
                            }
                        }
                    });
                    frame.src = result.chat_href;
                    form.hidden = true;
                    panel.hidden = false;
                    frame.focus();
                } catch (failure) {
                    error.textContent = failure.message || "Разговор недоступен. Попробуйте ещё раз.";
                    error.hidden = false;
                } finally {
                    form.dataset.assisting = "no";
                    button.disabled = false;
                }
                return;
            }
            if (event.submitter?.value === "scenario") return;
            if (event.submitter?.value === "publish" || event.submitter?.value === "save") {
                clearSessionDraft();
            } else if (WIZARD_STEPS.has(active)) {
                saveSessionDraft();
            }
            if (time?.value && !date.value) {
                event.preventDefault();
                showStep("timing");
                validateDeadline();
            } else if (value("task_type") === "web" && event.submitter?.value === "publish" &&
                !event.submitter.disabled && !event.defaultPrevented) {
                webPublish = {event};
            }
        });
        for (const input of [date, time]) {
            input?.addEventListener("input", () => time.setCustomValidity(""));
        }
        restoreSessionDraft();
        showStep(form.dataset.initialStep, false);
    }
})();

function isSafeDiscoveryHref(href, platform) {
    if (typeof href !== "string" || !href) return false;
    if (platform === "telegram") {
        return href.startsWith("https://t.me/") || href.startsWith("tg://user?id=");
    }
    return href.startsWith("https://vk.com/");
}

function bindDiscovery(form) {
    const field = (name) => form.elements.namedItem(name);

    function wire(platform, buttonSelector, outputSelector) {
        const button = form.querySelector(buttonSelector);
        const output = form.querySelector(outputSelector);
        if (!button || !output) return;
        let current;
        function reset() {
            current?.abort();
            output.replaceChildren();
            button.disabled = false;
        }
        form.addEventListener("input", (event) => {
            if (["queries", "usernames"].includes(event.target.name)) {
                event.target.setCustomValidity("");
                for (const input of form.querySelectorAll('input[name="source_ids"]')) input.setCustomValidity("");
            }
            if (!["platform", "platforms", "source_ids", "queries", "queries_match", "city"].includes(event.target.name)) return;
            if (platform === "vk" && (event.target.name === "city" || event.target.name === "platform") && field("city_id")) {
                field("city_id").value = "";
            }
            reset();
        });
        async function preview() {
            reset();
            const source = form.querySelector(
                `[data-source-platform="${platform}"] input[name="source_ids"]:checked:enabled`
            );
            const queries = field("queries")?.value.trim() || "";
            if (!queries) {
                output.textContent = "Введите хотя бы одну фразу.";
                return;
            }
            const request = new AbortController();
            current = request;
            button.disabled = true;
            output.textContent = "Идёт поиск…";
            const params = new URLSearchParams({
                platform,
                queries,
                queries_match: field("queries_match")?.value || "any",
            });
            if (platform === "vk" && field("city")) {
                params.set("city", field("city").value);
            }
            for (const input of form.querySelectorAll('input[name="source_types"]')) {
                if (!input.disabled) params.append("source_types", input.value);
            }
            if (source) params.set("source_id", source.value);
            if (platform === "vk" && field("city_id")?.value) params.set("city_id", field("city_id").value);
            try {
                const response = await fetch(output.dataset.discoveryEndpoint + "?" + params, { signal: request.signal });
                const data = await response.json();
                if (request.signal.aborted) return;
                if (!response.ok) {
                    output.replaceChildren();
                    const message = document.createElement("p");
                    message.textContent = data.hint || data.detail || "Поиск недоступен.";
                    output.append(message);
                    if (
                        data.code === "population_auth_required" ||
                        data.code === "task_connection_owner_required" ||
                        data.code === "telegram_grant_required"
                    ) {
                        const connect = document.createElement("button");
                        connect.type = "button";
                        connect.className = "ui-button ui-button-quiet";
                        connect.dataset.dialogOpen = "source-connect-dialog";
                        connect.dataset.sourceConnect = platform;
                        connect.dataset.connectTitle = platform === "telegram" ? "Telegram" : "ВКонтакте";
                        connect.textContent = platform === "telegram" ? "Настроить Telegram в пространстве" : "Подключить VK";
                        output.append(connect);
                    }
                    return;
                }
                if (platform === "vk" && field("city_id")) {
                    field("city_id").value = data.city_id || "";
                }
                if (platform === "vk" && data.city_ambiguous) {
                    const label = document.createElement("label");
                    label.className = "task-editor-label";
                    label.textContent = "Найдено несколько городов. Уточните регион";
                    const select = document.createElement("select");
                    select.className = "ui-control task-editor-input";
                    select.add(new Option("Выберите город", ""));
                    for (const city of data.cities) {
                        select.add(new Option([city.title, city.region, city.country].filter(Boolean).join(", "), city.id));
                    }
                    select.addEventListener("change", () => {
                        if (field("city_id")) field("city_id").value = select.value;
                        if (select.value) preview();
                    });
                    label.append(select);
                    output.replaceChildren(label);
                    select.focus();
                    return;
                }
                const list = document.createElement("ul");
                const entities = Array.isArray(data.entities) ? data.entities : [];
                for (const item of entities) {
                    const li = document.createElement("li");
                    const prefix =
                        item.kind === "person"
                            ? "Человек · "
                            : platform === "telegram"
                              ? "Канал / группа · "
                              : "Сообщество · ";
                    const labelText = prefix + (item.name || item.external_id || "");
                    if (isSafeDiscoveryHref(item.href, platform)) {
                        const a = document.createElement("a");
                        a.href = item.href;
                        a.target = "_blank";
                        a.rel = "noopener noreferrer";
                        a.textContent = labelText;
                        li.append(a);
                    } else {
                        const span = document.createElement("span");
                        span.textContent = labelText;
                        li.append(span);
                    }
                    list.append(li);
                }
                output.replaceChildren();
                const summary = document.createElement("p");
                summary.textContent = entities.length
                    ? data.limited
                        ? "Первые совпадения"
                        : "Совпадения"
                    : "Совпадений нет.";
                output.append(summary);
                if (entities.length) output.append(list);
            } catch {
                if (!request.signal.aborted) output.textContent = "Поиск недоступен. Попробуйте ещё раз.";
            } finally {
                if (!request.signal.aborted) button.disabled = false;
            }
        }
        button.addEventListener("click", preview);
    }

    wire("vk", "[data-discovery-check]", "[data-discovery-result]");
    wire("telegram", "[data-telegram-discovery-check]", "[data-telegram-discovery-result]");
}
function bindVkCityLookup(form) {
    const cityInput = form.elements.namedItem("city");
    const cityIdInput = form.elements.namedItem("city_id");
    const button = form.querySelector("[data-vk-city-lookup]");
    const output = form.querySelector("[data-vk-city-result]");
    if (!cityInput || !cityIdInput || !output) return;
    const endpoint = output.dataset.vkCitiesEndpoint || "/web/tasks/vk-cities";
    let current = null;
    let timer = null;

    function renderSelected(label, id) {
        output.replaceChildren();
        const pill = document.createElement("span");
        pill.className = "task-editor-city-pill";
        pill.textContent = `Выбран город: ${label} (VK ID ${id})`;
        const clearBtn = document.createElement("button");
        clearBtn.type = "button";
        clearBtn.className = "task-editor-city-clear";
        clearBtn.setAttribute("aria-label", "Очистить город");
        clearBtn.textContent = "×";
        clearBtn.addEventListener("click", () => {
            cityInput.value = "";
            cityIdInput.value = "";
            output.replaceChildren();
            cityInput.focus();
        });
        pill.append(" ", clearBtn);
        output.append(pill);
    }

    async function lookup(manual = false) {
        const query = cityInput.value.trim();
        current?.abort();
        if (!query) {
            cityIdInput.value = "";
            output.replaceChildren();
            return;
        }
        if (query.length < 2) {
            if (manual) output.textContent = "Введите минимум 2 буквы названия города.";
            return;
        }
        const request = new AbortController();
        current = request;
        if (button) button.disabled = true;
        output.textContent = "Ищем город в VK…";
        const params = new URLSearchParams({ q: query });
        if (cityIdInput.value) params.set("city_id", cityIdInput.value);
        try {
            const response = await fetch(`${endpoint}?${params}`, { signal: request.signal });
            const data = await response.json();
            if (request.signal.aborted) return;
            if (!response.ok) {
                cityIdInput.value = "";
                output.textContent = data.hint || data.detail || "Не удалось определить город.";
                return;
            }
            const cities = Array.isArray(data.cities) ? data.cities : [];
            if (!cities.length) {
                cityIdInput.value = "";
                output.textContent = "Город не найден. Проверьте написание.";
                return;
            }
            if (data.city_id) {
                const match = cities.find((item) => item.id === data.city_id) || cities[0];
                cityIdInput.value = String(data.city_id);
                const label = [match.title, match.region].filter(Boolean).join(", ");
                renderSelected(label || query, data.city_id);
                return;
            }
            cityIdInput.value = "";
            const wrap = document.createElement("label");
            wrap.className = "task-editor-label";
            wrap.textContent = "Найдено несколько городов — выберите нужный:";
            const select = document.createElement("select");
            select.className = "ui-control task-editor-input";
            select.setAttribute("data-vk-city-select", "1");
            select.add(new Option("Выберите город из списка…", ""));
            for (const city of cities) {
                const label = [city.title, city.region, city.country].filter(Boolean).join(", ");
                select.add(new Option(`${label} (ID ${city.id})`, String(city.id)));
            }
            select.addEventListener("change", () => {
                if (!select.value) {
                    cityIdInput.value = "";
                    return;
                }
                const picked = cities.find((item) => String(item.id) === select.value);
                cityIdInput.value = select.value;
                if (picked) {
                    cityInput.value = picked.title || cityInput.value;
                    renderSelected([picked.title, picked.region].filter(Boolean).join(", "), picked.id);
                }
            });
            wrap.append(select);
            output.replaceChildren(wrap);
            if (manual) select.focus();
        } catch {
            if (!request.signal.aborted) output.textContent = "Поиск города временно недоступен.";
        } finally {
            if (!request.signal.aborted && button) button.disabled = false;
        }
    }

    cityInput.addEventListener("input", () => {
        cityIdInput.value = "";
        clearTimeout(timer);
        if (!cityInput.value.trim()) {
            current?.abort();
            output.replaceChildren();
            return;
        }
        timer = setTimeout(() => lookup(false), 350);
    });
    button?.addEventListener("click", () => {
        clearTimeout(timer);
        lookup(true);
    });
}
document.querySelectorAll("[data-task-editor]").forEach((form) => {
    bindDiscovery(form);
    bindVkCityLookup(form);
});
