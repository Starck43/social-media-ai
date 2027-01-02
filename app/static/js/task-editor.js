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
        const sourceChoices = () => Array.from(form.querySelectorAll("[data-source-platform]"));

        const instruction = form.querySelector("[data-wizard-instruction]");
        async function previewInstruction() {
            if (!instruction) return;
            const id = value("scenario_id");
            instruction.hidden = !id;
            const output = instruction.querySelector("[data-wizard-preview]");
            if (output.dataset.scenario === id) return;
            output.replaceChildren();
            output.dataset.scenario = "";
            if (!instruction.open || !id) return;
            output.dataset.scenario = id;
            output.textContent = "Загрузка инструкции…";
            try {
                const response = await fetch("/web/scenarios/" + encodeURIComponent(id) + "/preview", {cache: "no-store"});
                if (!response.ok || response.redirected) throw new Error();
                const html = await response.text();
                if (output.dataset.scenario !== id) return;
                const doc = new DOMParser().parseFromString(html, "text/html");
                output.replaceChildren(...doc.body.childNodes);
            } catch {
                if (output.dataset.scenario !== id) return;
                output.dataset.scenario = "";
                output.textContent = "Не удалось загрузить инструкцию.";
            }
        }
        instruction?.addEventListener("toggle", previewInstruction);
        const stepper = form.querySelector("[data-wizard-stepper]");
        const mainHint = form.querySelector("[data-main-hint]");
        const draftStatus = form.closest(".task-editor")?.querySelector("[data-draft-status]");
        const draftBar = form.closest(".task-editor")?.querySelector("[data-draft-bar]");
        const draftEndpoint = form.dataset.draftEndpoint || "";
        // Explicit source launches must neither restore nor overwrite a separate new-task draft.
        const sourceLaunch = !form.dataset.taskId && form.querySelector('input[name="source_ids"]:checked');
        const draftStorageKey = `task-wizard-draft:${form.dataset.taskId || "new"}`;
        const WIZARD_STEPS = new Set(["type", "web", "mail", "documents", "crm", "work", "platform", "sources", "period", "scenario", "schedule"]);
        const DRAFT_FIELDS = [
            "web_mode", "web_query", "web_urls", "web_max_results", "web_fetch_top_n",
            "web_max_bytes", "web_timeout_seconds", "web_save_evidence",
            "web_data_boundary", "web_scenario_id", "web_target_brands", "web_target_competitors", "web_target_hashtags", "web_target_influencer_names", "web_target_keywords_list", "web_target_topic_list", "web_result_hint",
            "disk_key", "disk_limit", "disk_draft", "crm_deal_files",
            "crm_connection_ids", "crm_scenario_id", "crm_entity_kind", "crm_dedup_key", "crm_destination", "crm_max_items",
            "mail_connection_ids", "mail_scenario_id",
            "work_scope", "work_status", "work_query", "work_max_items",
            "task_type", "platform", "platforms", "source_ids", "usernames",
            "queries", "queries_match", "city", "city_id",
            "window_type", "start_date", "end_date",
            "scenario_id", "collection_details_present", "collection_content_types", "collection_engagement_types",
            "schedule_type", "schedule_time", "schedule_cron",
            "cron_expr", "schedule_timezone", "digest_period",
        ];

        function selectedPlatforms() {
            const boxes = Array.from(form.querySelectorAll('input[name="platforms"]:checked:enabled'));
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
                    key === "disk_key" || key === "crm_connection_ids" || key === "mail_connection_ids" ||
                    key === "source_ids" ||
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
                    key === "disk_key" || key === "crm_connection_ids" || key === "mail_connection_ids" ||
                    key === "source_ids" ||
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
                if (key === "crm_deal_files") {
                    if (field(key)) field(key).checked = val === "yes";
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
            // Profile grants are actor-specific and must not enter agent drafts.
            payload.delete("mail_grant_refs");
            payload.delete("mail_grants_present");
            payload.delete("mail_grants_existing");
            payload.delete("mail_grants_change_confirmed");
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

        const dealFolders = form.querySelector("[data-deal-folders]");
        const scenarioEntities = JSON.parse(dealFolders?.dataset.scenarioEntities || "{}");
        const crmEntity = () => scenarioEntities[value("crm_scenario_id")] || value("crm_entity_kind") || "contact";
        function allowsDealFolders() {
            return value("task_type") === "crm" && crmEntity() === "deal";
        }
        const dealReview = () => allowsDealFolders() && field("crm_deal_files")?.checked;
        function wizardStepSequence() {
            const type = value("task_type") || "manual";
            if (type === "manual") {
                return [{ id: "type", label: "Тип задачи" }];
            }
            if (type === "documents") {
                return [{id: "type", label: "Тип задачи"}, {id: "documents", label: "Папка диска"},
                    {id: "schedule", label: "Расписание"}];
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
                    ...(dealReview() ? [{id: "documents", label: "Папки с договорами"}] : []),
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

        const eventIntent = form.querySelector("[data-event-intent]");
        eventIntent?.querySelector("[data-event-create]").addEventListener("click", () => {
            const save = form.querySelector("[data-task-save]");
            if (eventIntent.hidden || save.value !== "save") return;
            const marker = document.createElement("input");
            marker.type = "hidden";
            marker.name = "plan_event";
            marker.value = "yes";
            form.append(marker);
            form.requestSubmit(save);
            marker.remove();
        });

        const diskStatus = form.querySelector("[data-disk-status]");

        function updateChoices() {
            const incomplete = form.querySelector("[data-folder-draft]");
            const documents = value("task_type") === "documents";
            if (incomplete) incomplete.disabled = !documents;
            if (dealFolders) {
                for (const option of form.querySelectorAll("[data-crm-contact-option]")) {
                    option.hidden = crmEntity() !== "contact";
                    for (const input of option.querySelectorAll("input")) input.disabled = option.hidden;
                }
                dealFolders.hidden = !allowsDealFolders();
                field("crm_deal_files").disabled = dealFolders.hidden;
            }
            for (const input of form.querySelectorAll('[name="disk_draft"], [name="disk_limit"], [name="disk_key"], [name="remove_unavailable"]')) {
                input.disabled = !(documents || dealReview());
                if (input.dataset.provider === "google_drive") {
                    input.disabled = !documents;
                    input.parentElement.hidden = !documents;
                }
            }
            for (const row of form.querySelectorAll("[data-crm-entities]")) {
                row.hidden = !row.dataset.crmEntities.split(" ").includes(crmEntity());
                row.querySelector("input").disabled = row.hidden;
            }
            for (const group of form.querySelectorAll("[data-service-accounts]")) {
                const activeType = group.closest("[data-task-step]").dataset.taskStep === value("task_type");
                group.disabled = !activeType;
            }
            const calendarConnectors = form.querySelector("[data-work-calendar-connectors]");
            if (calendarConnectors) calendarConnectors.hidden = value("work_scope") !== "calendar";
            if (eventIntent) eventIntent.hidden = (value("task_type") || "manual") !== "manual";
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
            form.dispatchEvent(new Event("task-editor:scope"));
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
            if (save) save.value = ["social", "mail", "web", "crm", "work", "documents"].includes(value("task_type")) ? "publish" : "save";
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
            const isWeb = ["web", "crm", "work", "documents"].includes(value("task_type"));
            for (const box of form.querySelectorAll("[data-digest-field], [data-digest-note]")) box.hidden = isWeb;
            const digestInput = field("digest_period");
            if (digestInput && isWeb) digestInput.value = "no";
            const webMode = value("web_mode") || "global";
            for (const box of form.querySelectorAll("[data-web-query]")) box.hidden = webMode === "urls";
            for (const box of form.querySelectorAll("[data-web-urls]")) box.hidden = ["global", "query","exa"].includes(webMode);
            const scenario = Boolean(value("scenario_id"));
            previewInstruction();
            const noScenarioNote = form.querySelector("[data-no-scenario-note]");
            if (noScenarioNote) noScenarioNote.hidden = scenario;
            const payer = form.querySelector("[data-analysis-only]");
            if (payer) payer.hidden = !scenario;
            const payerInput = field("pay_with_own_account");
            if (payerInput) payerInput.disabled = !scenario;

        }

        const folderLayer = form.querySelector("[data-folder-layer]");
        const desktop = folderLayer && window.matchMedia("(min-width: 64rem)");
        function syncFolders() {
            if (!folderLayer) return;
            if (active !== "documents") {
                if (folderLayer.open) folderLayer.close();
                return;
            }
            const intro = form.querySelector("[data-folder-intro]");
            const aside = folderLayer.querySelector("aside");
            if (desktop.matches) folderLayer.before(intro);
            else aside.querySelector(".task-methodology-head").after(intro);
            if (folderLayer.open && folderLayer.matches(":modal") === desktop.matches) folderLayer.close();
            if (!folderLayer.open) desktop.matches ? folderLayer.show() : folderLayer.showModal();
        }
        folderLayer?.addEventListener("cancel", event => {
            event.preventDefault();
            showStep(dealReview() ? "crm" : "type");
        });
        desktop?.addEventListener("change", syncFolders);

        function showStep(step, focus = true) {
            const previous = active;
            active = panels.some((panel) => panel.dataset.taskStep === step) ? step : "main";
            for (const panel of panels) {
                panel.hidden = panel.dataset.taskStep !== active && !(panel.dataset.taskStep === "options" &&
                    ["timing", "people"].includes(active));
            }
            syncFolders();
            const details = [];
            if (date?.value) {
                const [year, month, day] = date.value.split("-");
                details.push([day, month, year].join(".") + (time.value ? " " + time.value : ""));
            }
            if (assignee?.value) {
                const assigneeLabel = assignee.selectedOptions?.[0]?.label
                    || assignee.closest("[data-popover-select]")?.querySelector("[data-popover-label]")?.textContent?.trim();
                if (assigneeLabel) details.push(assigneeLabel);
            }
            const platforms = selectedPlatforms();
            if (value("task_type") === "social" && platforms.length) {
                details.push("Мониторинг соцсетей");
                const selected = sourceChoices().filter((choice) =>
                    platforms.includes(choice.dataset.sourcePlatform) && choice.querySelector("input")?.checked
                );
                const name = selected[0]?.querySelector(".task-editor-source-name")?.textContent.trim();
                if (name) details.push(selected.length === 1 ? name : `${name} и ещё ${selected.length - 1}`);
            }
            if (value("task_type") === "web") details.push("Веб-исследование");
            if (value("task_type") === "mail") details.push("Почта и переписка");
            if (value("task_type") === "documents") details.push("Документы и файлы");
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
            if (active === "crm" || active === "mail") {
                const group = form.querySelector(`[data-task-step="${active}"] [data-service-accounts]`);
                if (group && !group.querySelector("input:checked:enabled")) {
                    group.querySelector("[data-service-status]").textContent = "Выберите хотя бы один доступный аккаунт.";
                    group.querySelector("input:enabled")?.focus();
                    return false;
                }
            }
            if (active === "documents") {
                if (!form.querySelector('[name="disk_key"]:checked')) {
                    diskStatus.textContent = "Выберите папку диска.";
                    return false;
                }
                if (!field("disk_limit").reportValidity()) return false;
            }
            if (active === "platform" && !platforms.length) {
                const first = form.querySelector('input[name="platforms"], input[name="platform"]');
                if (first) {
                    first.setCustomValidity("Выберите хотя бы одну платформу.");
                    first.reportValidity();
                }
                return false;
            }
            if (active === "sources") {
                const error = form.querySelector("[data-social-search]")?.dataset.scopeError;
                if (error) {
                    const input = field("queries");
                    input.setCustomValidity(error);
                    input.reportValidity();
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
                target = {manual: "main", documents: "documents", mail: "mail", web: "web", crm: "crm", work: "work", social: "platform"}[value("task_type")] || "main";
            }
            if (active === "type" && target === "main" && !form.querySelector("#create-title") && form.dataset.taskReturnCard) {
                window.location.assign(form.dataset.taskReturnCard);
                return;
            }
            if (active === "schedule" && value("task_type") === "documents" && button.classList.contains("task-editor-back")) {
                target = "documents";
            }
            if (active === "schedule" && value("task_type") === "mail" && !button.hasAttribute("data-task-next")) {
                target = "mail";
            }
            if (active === "schedule" && value("task_type") === "web" && !button.hasAttribute("data-task-next")) {
                target = "web";
            }
            if (active === "schedule" && value("task_type") === "crm" && !button.hasAttribute("data-task-next")) {
                target = dealReview() ? "documents" : "crm";
            }
            if (active === "crm" && button.hasAttribute("data-task-next") && dealReview()) target = "documents";
            if (active === "documents" && target === "type" && dealReview()) target = "crm";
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
                for (const choice of sourceChoices()) choice.querySelector("input").checked = false;
            }
            for (const input of form.querySelectorAll('input[name="platforms"], input[name="platform"], input[name="source_ids"], [name="usernames"], textarea[name="queries"], input[name="start_date"], input[name="end_date"]')) {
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
            if (value("task_type") === "social" && ["publish", "save"].includes(event.submitter?.value)) {
                form.dispatchEvent(new Event("task-editor:scope"));
                const step = !selectedPlatforms().length ? "platform"
                    : form.querySelector("[data-social-search]")?.dataset.scopeError ? "sources"
                    : form.dataset.collectionPeriodError ? "period" : "";
                if (step) {
                    event.preventDefault();
                    showStep(step);
                    validateSelection();
                    return;
                }
            }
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
        const grants = form.querySelector("[data-contact-adoption]");
        if (grants) {
            const list = grants.querySelector("[data-contact-grant-list]");
            const template = grants.querySelector("[data-contact-grant-template]");
            const status = grants.querySelector("[data-contact-grant-status]");
            const more = grants.querySelector("[data-contact-grant-more]");
            let next = null;
            let request = null;
            const selectedSources = () => Array.from(
                form.querySelectorAll('input[name="mail_connection_ids"]:checked'), input => input.value
            ).sort();
            const reset = () => {
                request?.abort();
                next = null;
                more.hidden = true;
                for (const row of list.querySelectorAll("label")) {
                    if (!row.querySelector("input").checked) row.remove();
                }
            };
            async function load(append) {
                if (!append) reset();
                const sources = selectedSources();
                if (!sources.length || sources.length > 20) {
                    status.textContent = "Выберите от одного до 20 почтовых аккаунтов.";
                    return;
                }
                if (form.querySelector('input[name="mail_connection_ids"]:checked:not([data-contact-adoption-source])')) {
                    status.textContent = "Для разрешений профилей выберите только почту с разрешённым журналом IMAP.";
                    return;
                }
                request?.abort();
                const current = request = new AbortController();
                const body = new URLSearchParams({
                    workspace_id: grants.dataset.workspaceId,
                    _csrf: String(new FormData(form).get("_csrf") || ""),
                });
                for (const id of sources) body.append("connection_ids", id);
                if (append && next !== null) body.set("before_id", String(next));
                more.disabled = true;
                try {
                    const response = await fetch("/web/contacts/profiles/adoption-choices", {
                        method: "POST", body, signal: current.signal, cache: "no-store", redirect: "error",
                    });
                    if (!response.ok) throw new Error();
                    const result = await response.json();
                    if (request !== current || selectedSources().join(",") !== sources.join(",")) return;
                    const rows = new Map(Array.from(list.querySelectorAll("label"), row => [
                        row.querySelector("input").value, row,
                    ]));
                    for (const item of result.items || []) {
                        if (typeof item.ref !== "string" || typeof item.label !== "string") continue;
                        let row = rows.get(item.ref);
                        if (!row) {
                            row = template.content.firstElementChild.cloneNode(true);
                            row.querySelector("input").value = item.ref;
                            list.append(row);
                            rows.set(item.ref, row);
                        }
                        row.querySelector("[data-contact-grant-label]").textContent = item.label;
                    }
                    next = Number.isSafeInteger(result.next_before_id) && result.next_before_id > 0
                        ? result.next_before_id : null;
                    more.hidden = next === null;
                    status.textContent = result.items?.length
                        ? "Отметьте нужные разрешения. Невыбранные разрешения не будут использованы."
                        : "Нет действующих разрешений для выбранных аккаунтов.";
                } catch (error) {
                    if (!current.signal.aborted) status.textContent = "Не удалось загрузить разрешения.";
                } finally {
                    if (request === current) more.disabled = false;
                }
            }
            grants.querySelector("[data-contact-grant-refresh]").addEventListener("click", () => load(false));
            more.addEventListener("click", () => load(true));
            form.addEventListener("change", event => {
                if (event.target.matches('input[name="mail_connection_ids"]')) {
                    reset();
                    status.textContent = "Аккаунты изменились. Загрузите разрешения заново и проверьте отмеченные.";
                }
            });
        }
        for (const group of form.querySelectorAll("[data-service-accounts]")) {
            function move(input) {
                const parent = group.querySelector(input.checked ? "[data-service-selected]" : "[data-service-available]");
                if (input.parentElement.parentElement !== parent) parent.append(input.parentElement);
            }
            group.querySelectorAll("input").forEach(move);
            group.addEventListener("change", event => {
                move(event.target);
                event.target.focus({preventScroll: true});
                group.querySelector("[data-service-status]").textContent =
                    "Выбрано аккаунтов: " + group.querySelector("[data-service-selected]").childElementCount;
            });

            const step = group.closest("[data-task-step]");
            const kind = step.dataset.taskStep;
            const dialog = document.getElementById("source-connect-dialog");
            let request;
            async function refresh() {
                if (!group.isConnected || group.disabled) return;
                request?.abort();
                const current = request = new AbortController();
                try {
                    const response = await fetch("/web/tasks/service-inputs?task_kind=" + kind, {
                        signal: current.signal, cache: "no-store", redirect: "error"
                    });
                    if (!response.ok) throw new Error();
                    const fragment = document.createElement("template");
                    fragment.innerHTML = await response.text();
                    const fresh = fragment.content.querySelector("[data-service-accounts]");
                    if (fresh?.dataset.taskInputs !== group.dataset.taskInputs) throw new Error();
                    if (request !== current || !group.isConnected || group.disabled) return;
                    // Reconcile at response time so intervening user changes and their order survive.
                    const available = new Map(Array.from(fresh.querySelectorAll("input"), node => [node.value, node]));
                    const selected = fresh.querySelector("[data-service-selected]");
                    let missing = false;
                    for (const old of group.querySelectorAll("input:checked")) {
                        const input = available.get(old.value);
                        if (!input) {
                            missing = true;
                            continue;
                        }
                        input.checked = true;
                        selected.append(input.parentElement);
                    }
                    if (missing) fresh.querySelector("[data-service-status]").textContent =
                        "Часть аккаунтов недоступна. Проверьте права и выберите источники заново.";
                    group.replaceChildren(...fresh.childNodes);
                    updateChoices();
                } catch (error) {
                    if (current.signal.aborted) return;
                    group.querySelector("[data-service-status]").textContent =
                        "Не удалось обновить подключения. Повторите проверку.";
                }
            }
            step.addEventListener("click", event => {
                if (event.target.closest("[data-source-connect]")) {
                    dialog?.addEventListener("close", refresh, {once: true});
                }
            });
        }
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
            if (!["platform", "platforms", "source_ids", "queries", "queries_match", "city", "city_id"].includes(event.target.name)) return;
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
                if (platform === "vk" && data.city_ambiguous) {
                    output.textContent = "Уточните регион в списке городов.";
                    form.querySelector("[data-vk-cities-endpoint] [data-popover-trigger]")?.click();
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
                    if (item.kind === "community" && output.hasAttribute("data-save-community")) {
                        const address = platform === "vk" ? "club" + Math.abs(item.numeric_id) : item.screen_name;
                        if (platform === "vk" ? /^club[1-9]\d*$/.test(address) : /^[a-zA-Z][a-zA-Z0-9_]{3,31}$/.test(address || "")) {
                            const add = document.createElement("a");
                            add.href = "/web/sources/new?" + new URLSearchParams({
                                platform, source_type: platform === "vk" ? "group" : "channel", external_id: address,
                            });
                            add.target = "_blank";
                            add.rel = "noopener noreferrer";
                            add.className = "ui-button ui-button-quiet";
                            add.textContent = "Добавить в источники";
                            li.append(add);
                        }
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
document.querySelectorAll("[data-task-editor]").forEach((form) => {
    bindDiscovery(form);
});
