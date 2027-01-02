/* P23-T54: Natural-language 5-step scenario builder, 10 role templates, and floating dock sidebar sync. */
(function () {
    "use strict";

    const EXTERNAL_WRITE_ACTIONS = new Set(["draft_reply", "create_task", "external_notify"]);

    function setPopoverValue(baseId, value) {
        const trigger = document.getElementById(`${baseId}-trigger`);
        const panel = document.getElementById(`${baseId}-popover`);
        const popover = trigger?.closest("[data-popover-select]");
        if (!popover || !panel) return;
        const hidden = popover.querySelector("[data-popover-value]");
        const val = String(value || "");
        if (hidden) hidden.value = val;
        let matchedLabel = "";
        panel.querySelectorAll("[data-popover-option]").forEach((opt) => {
            const match = String(opt.dataset.popoverOption || "") === val;
            opt.setAttribute("aria-selected", match ? "true" : "false");
            if (match) {
                const lbl = opt.querySelector("[data-popover-option-label]") || opt.querySelector("span");
                matchedLabel = lbl ? lbl.textContent.trim() : val;
            }
        });
        const labelEl = popover.querySelector("[data-popover-label]");
        if (labelEl && matchedLabel) labelEl.textContent = matchedLabel;
    }

    function boot() {
        const builder = document.querySelector("[data-nl-scenario-builder]");
        if (!builder) return;

        const promptForm = builder.querySelector("[data-nl-prompt-form]");
        const promptInput = builder.querySelector("[data-nl-prompt-input]");
        const statusEl = builder.querySelector("[data-nl-status]");
        const previewForm = builder.querySelector("[data-nl-step-preview]");
        const missingHint = builder.querySelector("[data-nl-missing-hint]");
        const hitlToggle = builder.querySelector("[data-nl-hitl-toggle]");
        const hitlNote = builder.querySelector("[data-nl-hitl-note]");
        let currentDraft = null;

        function setStatus(text) {
            if (statusEl) statusEl.textContent = text || "";
        }

        function enforceHitlLock() {
            if (!previewForm || !hitlToggle) return;
            const actionVal = previewForm.querySelector('input[name="action"]')?.value || "today_brief";
            const locked = EXTERNAL_WRITE_ACTIONS.has(actionVal);
            if (locked) {
                hitlToggle.checked = true;
                hitlToggle.setAttribute("data-hitl-locked", "1");
                if (hitlNote) {
                    hitlNote.textContent = "Обязательная защита HITL включена: внешние записи не выполняются без подтверждения.";
                }
            } else {
                hitlToggle.removeAttribute("data-hitl-locked");
                if (hitlNote) {
                    hitlNote.textContent = "Информационная сводка без внешних записей; при желании можно оставить ручную проверку.";
                }
            }
        }

        function pushPreviewToDock(openDrawer) {
            if (!currentDraft) return;
            document.dispatchEvent(
                new CustomEvent("chat-dock:update-sidebar", {
                    detail: {
                        step_preview: {
                            title: currentDraft.name || "Превью 5 шагов",
                            steps: Array.isArray(currentDraft.steps) ? currentDraft.steps : [],
                        },
                    },
                })
            );
            if (openDrawer) {
                const toggle = document.getElementById("chat-dock-toggle");
                if (toggle) toggle.click();
            }
        }

        function applyDraft(draft) {
            if (!draft || !previewForm) return;
            currentDraft = draft;
            previewForm.hidden = false;

            const setField = (name, val) => {
                const el = previewForm.querySelector(`[data-nl-field="${name}"]`);
                if (el) el.value = val == null ? "" : String(val);
            };
            setField("template_slug", draft.template_slug || "");
            setField("task_type", draft.task_type || "general");
            setField("description", draft.description || "");
            setField("name", draft.name || "");
            setField("instruction", draft.instruction || "");

            setPopoverValue("nl-step-trigger", draft.trigger || "daily_0900");
            setPopoverValue("nl-step-action", draft.action || "today_brief");
            setPopoverValue("nl-step-export", draft.export_format || "none");

            const selectedSources = new Set(Array.isArray(draft.sources) ? draft.sources : []);
            previewForm.querySelectorAll("[data-nl-source-check]").forEach((cb) => {
                cb.checked = selectedSources.has(cb.dataset.nlSourceCheck || "");
            });

            const selectedSkills = new Set(Array.isArray(draft.skills) ? draft.skills : []);
            previewForm.querySelectorAll("[data-nl-skill-check]").forEach((cb) => {
                cb.checked = selectedSkills.has(cb.dataset.nlSkillCheck || "");
            });

            if (hitlToggle) {
                hitlToggle.checked = draft.require_hitl !== false;
            }
            enforceHitlLock();

            if (missingHint) {
                const missing = Array.isArray(draft.missing_sources) ? draft.missing_sources : [];
                missingHint.textContent = missing.length
                    ? `Не подключено сервисов: ${missing.length} (можно подключить по ссылке рядом)`
                    : "Все выбранные сервисы подключены";
            }

            pushPreviewToDock(false);
            previewForm.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }

        async function requestDraft(params) {
            if (!promptForm) return;
            const csrf = promptForm.querySelector('input[name="_csrf"]')?.value || "";
            const fd = new FormData();
            fd.set("_csrf", csrf);
            if (params.prompt) fd.set("prompt", params.prompt);
            if (params.template_slug) fd.set("template_slug", params.template_slug);

            setStatus("Собираем 5 шагов сценария без сохранения…");
            try {
                const res = await fetch(promptForm.action, {
                    method: "POST",
                    body: fd,
                    credentials: "same-origin",
                    headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
                });
                const data = await res.json();
                if (!res.ok || !data.ok) {
                    setStatus(data.message || "Не удалось собрать превью сценария.");
                    return;
                }
                setStatus("Черновик из 5 шагов готов — отредактируйте любой шаг и нажмите «Сохранить сценарий».");
                applyDraft(data.draft);
            } catch (_) {
                setStatus("Ошибка сети при построении превью. Попробуйте ещё раз.");
            }
        }

        promptForm?.addEventListener("submit", (event) => {
            event.preventDefault();
            const text = (promptInput?.value || "").trim();
            if (!text) {
                setStatus("Введите описание сценария словами или выберите один из 10 шаблонов ниже.");
                promptInput?.focus();
                return;
            }
            requestDraft({ prompt: text });
        });

        builder.addEventListener("click", (event) => {
            const tplBtn = event.target.closest("[data-nl-load-template]");
            if (tplBtn) {
                const slug = tplBtn.dataset.nlLoadTemplate || "";
                if (slug) requestDraft({ template_slug: slug });
                return;
            }
            if (event.target.closest("[data-nl-sync-dock]")) {
                pushPreviewToDock(true);
                return;
            }
            if (event.target.closest("[data-nl-open-dock]")) {
                if (currentDraft) pushPreviewToDock(true);
                else document.getElementById("chat-dock-toggle")?.click();
            }
        });

        hitlToggle?.addEventListener("change", () => {
            if (hitlToggle.getAttribute("data-hitl-locked") === "1" && !hitlToggle.checked) {
                hitlToggle.checked = true;
            }
        });

        previewForm?.addEventListener("click", (event) => {
            if (event.target.closest("[data-popover-option]")) {
                window.setTimeout(enforceHitlLock, 0);
            }
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
