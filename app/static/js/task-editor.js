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
        let active = "main";

        function updateChoices() {
            const platform = value("platform");
            for (const choice of sourceChoices) {
                const input = choice.querySelector("input");
                choice.hidden = choice.dataset.sourcePlatform !== platform;
                input.disabled = choice.hidden;
            }
            const fixedWindow = form.querySelector("[data-window-fields]");
            if (fixedWindow) fixedWindow.hidden = value("window_type") !== "fixed";
            const schedule = form.querySelector("[data-schedule-fields]");
            if (!schedule) return;
            const scheduleType = value("schedule_type");
            schedule.hidden = scheduleType === "once";
            schedule.querySelector("[data-schedule-time]").hidden = scheduleType === "cron";
            schedule.querySelector("[data-schedule-cron]").hidden = scheduleType !== "cron";
            const scenario = Boolean(value("scenario_id"));
            const payer = form.querySelector("[data-analysis-only]");
            payer.hidden = !scenario;
            field("pay_with_own_account").disabled = !scenario;
            const digest = field("digest");
            if (!scenario) digest.value = "no";
            digest.querySelector('option[value="yes"]')?.toggleAttribute("disabled", !scenario);
            form.querySelector("[data-digest-note]").hidden = scenario;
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
            if (value("task_type") === "social" && value("platform")) details.push("Мониторинг соцсетей");
            summary.textContent = details.join(" · ");
            summary.hidden = !details.length;
            updateChoices();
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
            if (active === "platform" && !value("platform")) {
                const first = form.querySelector('input[name="platform"]');
                if (first) {
                    first.setCustomValidity("Выберите платформу.");
                    first.reportValidity();
                }
                return false;
            }
            if (active === "sources") {
                const inputs = sourceChoices.map((choice) => choice.querySelector("input")).filter((input) => !input.disabled);
                if (!inputs.some((input) => input.checked)) {
                    inputs[0]?.setCustomValidity("Выберите хотя бы один источник.");
                    inputs[0]?.reportValidity();
                    return false;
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
            showStep(active === "type" && value("task_type") === "manual" && button.hasAttribute("data-task-next")
                ? "main"
                : button.dataset.taskGo);
        });
        form.addEventListener("change", (event) => {
            const name = event.target.name;
            if (name === "platform" || name === "task_type") {
                for (const choice of sourceChoices) choice.querySelector("input").checked = false;
            }
            for (const input of form.querySelectorAll('input[name="platform"], input[name="source_ids"]')) {
                input.setCustomValidity("");
            }
            updateChoices();
        });
        form.addEventListener("keydown", (event) => {
            if (event.key === "Enter" && active !== "main" && event.target.tagName === "INPUT") {
                event.preventDefault();
            }
        });
        form.addEventListener("invalid", (event) => {
            showStep(event.target.closest("[data-task-step]")?.dataset.taskStep || "main", false);
        }, true);
        form.addEventListener("submit", (event) => {
            if (event.submitter?.value === "scenario") return;
            if (time?.value && !date.value) {
                event.preventDefault();
                showStep("timing");
                validateDeadline();
            }
        });
        for (const input of [date, time]) {
            input?.addEventListener("input", () => time.setCustomValidity(""));
        }
        showStep(form.dataset.initialStep, form.dataset.initialStep !== "main");
    }
})();

// P22-T08: read-only discovery preview for the «Кто искать» step.
(() => {
    for (const form of document.querySelectorAll("[data-task-editor]")) {
        const button = form.querySelector("[data-discovery-check]");
        const output = form.querySelector("[data-discovery-result]");
        if (!button || !output) continue;
        const field = (name) => form.elements.namedItem(name);
        const cityId = field("collection_discovery_city_id");
        const cityName = field("collection_discovery_city");

        function line(text, kind) {
            const node = document.createElement("p");
            node.textContent = text;
            if (kind === "error") node.className = "text-rose-600 dark:text-rose-400";
            return node;
        }

        function renderCities(cities) {
            if (!cities || cities.length < 2) return;
            const wrap = document.createElement("div");
            wrap.className = "space-y-1";
            wrap.append(line("Город неоднозначен — выберите нужный:"));
            for (const city of cities) {
                const label = document.createElement("label");
                label.className = "flex items-center gap-2";
                const radio = document.createElement("input");
                radio.type = "radio";
                radio.name = "discovery-city-choice";
                radio.value = String(city.id);
                radio.checked = cityId && Number(cityId.value) === city.id;
                radio.addEventListener("change", () => {
                    if (cityId) cityId.value = String(city.id);
                });
                const text = [city.title, city.region, city.country].filter(Boolean).join(", ");
                label.append(radio, document.createTextNode(text));
                wrap.append(label);
            }
            output.append(wrap);
        }

        button.addEventListener("click", async () => {
            output.replaceChildren(line("Ищу…"));
            button.disabled = true;
            const params = new URLSearchParams({
                queries: field("collection_discovery_queries")?.value || "",
                city: cityName?.value || "",
                kinds:
                    [
                        field("collection_people")?.checked ? "people" : "",
                        field("collection_communities")?.checked ? "communities" : "",
                    ]
                        .filter(Boolean)
                        .join(",") || "people,communities",
            });
            if (cityId?.value) params.set("city_id", cityId.value);
            try {
                const response = await fetch(`${output.dataset.discoveryEndpoint}?${params}`, {
                    headers: { Accept: "application/json" },
                    credentials: "same-origin",
                });
                const payload = await response.json();
                output.replaceChildren();
                if (!response.ok) {
                    output.append(line(payload.hint || "Поиск не удался", "error"));
                    return;
                }
                const people = payload.entities.filter((item) => item.kind === "person").length;
                const communities = payload.entities.length - people;
                output.append(line(`Найдено: людей ${people}, сообществ ${communities}.`));
                renderCities(payload.cities);
                for (const item of payload.entities.slice(0, 6)) {
                    const link = document.createElement("a");
                    link.href = item.href;
                    link.target = "_blank";
                    link.rel = "noopener noreferrer";
                    link.className = "block underline";
                    link.textContent = `${item.kind === "person" ? "Человек" : "Сообщество"}: ${item.name || item.external_id}`;
                    output.append(link);
                }
            } catch (error) {
                output.replaceChildren(line("Поиск недоступен, попробуйте ещё раз", "error"));
            } finally {
                button.disabled = false;
            }
        });
    }
})();
