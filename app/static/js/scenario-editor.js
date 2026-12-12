(function () {
    "use strict";

    function readJsonConfig(id) {
        const el = document.getElementById(id);
        if (!el) return {};
        try {
            return JSON.parse(el.textContent || "{}") || {};
        } catch (_) {
            return {};
        }
    }

    function sortModelsForMode(models, includeMedia) {
        const list = Array.isArray(models) ? models.slice() : [];
        const score = (m) => {
            const successBalance = Number(m.use_count || 0) - Number(m.fail_count || 0);
            const sourceRank = m.source === "personal" ? 1 : 0;
            const tier = includeMedia ? Number(m.media_tier || 0) : 0;
            return [tier, m.is_default ? 1 : 0, successBalance, sourceRank, -Number(m.id || 0)];
        };
        const compare = (a, b) => {
            const sa = score(a);
            const sb = score(b);
            for (let i = 0; i < sa.length; i += 1) {
                if (sa[i] !== sb[i]) return sb[i] - sa[i];
            }
            return String(a.name || "").localeCompare(String(b.name || ""));
        };
        if (includeMedia) {
            const mediaCapable = list.filter((m) => Number(m.media_tier || 0) > 0);
            return (mediaCapable.length ? mediaCapable : list).sort(compare);
        }
        return list.filter((m) => m.supports_text !== false).sort(compare);
    }

    function syncPopoverControl(baseId, value, fallbackLabel) {
        const trigger = document.getElementById(`${baseId}-trigger`);
        const panel = document.getElementById(`${baseId}-popover`);
        const popover = trigger?.closest("[data-popover-select]");
        if (!popover || !panel) return;
        const hidden = popover.querySelector("[data-popover-value]");
        const val = value == null ? "" : String(value);
        if (hidden && hidden.value !== val) {
            hidden.value = val;
        }
        let matchedLabel = fallbackLabel || "";
        panel.querySelectorAll("[data-popover-option]").forEach((opt) => {
            const isMatch = String(opt.dataset.popoverOption || "") === val;
            opt.setAttribute("aria-selected", isMatch ? "true" : "false");
            if (isMatch) {
                const lbl = opt.querySelector("[data-popover-option-label]") || opt.querySelector("span");
                matchedLabel = lbl ? lbl.textContent.trim() : val;
            }
        });
        const labelEl = popover.querySelector("[data-popover-label]");
        if (labelEl && matchedLabel) {
            labelEl.textContent = matchedLabel;
        }
    }

    window.scenarioList = function scenarioList() {
        return {
            filterScope: "all",
            searchQuery: "",
            expandedRows: {},

            matchesRow(isTemplate, searchText) {
                if (this.filterScope === "mine" && isTemplate) return false;
                if (this.filterScope === "templates" && !isTemplate) return false;
                const q = (this.searchQuery || "").trim().toLowerCase();
                if (!q) return true;
                return String(searchText || "").toLowerCase().includes(q);
            },

            groupHasVisible(groupKey) {
                const section = document.querySelector(`[data-scenario-group-panel="${groupKey}"]`);
                if (!section) return true;
                const rows = Array.from(section.querySelectorAll("[data-scenario-row]"));
                if (!rows.length) return false;
                return rows.some((row) => {
                    const isTpl = row.dataset.isTemplate === "true";
                    const text = row.dataset.searchText || "";
                    return this.matchesRow(isTpl, text);
                });
            },

            toggleRow(rowKey) {
                this.expandedRows[rowKey] = !this.expandedRows[rowKey];
            },

            isExpanded(rowKey) {
                return Boolean(this.expandedRows[rowKey]);
            },
        };
    };

    window.scenarioEditor = function scenarioEditor(explicitConfig) {
        const config = explicitConfig && typeof explicitConfig === "object"
            ? explicitConfig
            : readJsonConfig("scenario-editor-config");

        const isCreate = Boolean(config.create);
        const allModels = Array.isArray(config.models) ? config.models : [];
        const promptSpecs = config.promptSpecs || {};
        const taskTypeLabels = config.taskTypeLabels || {};
        const taskTypeDescriptions = config.taskTypeDescriptions || {};
        const effortHints = config.effortHints || {};
        const effortLabels = config.effortLabels || {};
        const socialPlatforms = config.socialPlatforms || [];
        const availableVariables = config.availableVariables || {};
        const templates = Array.isArray(config.templates) ? config.templates : [];
        const storageKey = config.scenarioId ? `scenario.usage.panel.${config.scenarioId}` : "scenario.usage.panel";

        let initialPanelOpen = true;
        try {
            if (window.sessionStorage.getItem(storageKey) === "closed") {
                initialPanelOpen = false;
            }
        } catch (_) {
            initialPanelOpen = true;
        }

        const initialTemplateSlug = config.initialTemplateSlug || "";
        const isDuplicateDraft = Boolean(config.isDuplicateDraft);
        const initialVars = Array.isArray(config.selectedPromptVariables)
            ? config.selectedPromptVariables.slice()
            : [];
        const initialFocus = Array.isArray(config.selectedFocusOptions)
            ? config.selectedFocusOptions.slice()
            : [];
        const initialAnalysis = Array.isArray(config.selectedAnalysisTypes)
            ? config.selectedAnalysisTypes.slice()
            : [];
        const visualScopeMeta = config.visualScopeMeta || {};
        const toxicityLevels = Array.isArray(visualScopeMeta.toxicityLevels) ? visualScopeMeta.toxicityLevels : [];
        const effortOrder = ["low", "medium", "high"];
        const toxicityOrder = ["low", "medium", "high"];

        const cloneVisualScope = (src) => {
            const s = src && typeof src === "object" ? src : {};
            return {
                sentiment_categories: Array.isArray(s.sentiment_categories)
                    ? s.sentiment_categories.slice()
                    : ["negative", "neutral", "positive"],
                topic_presets: Array.isArray(s.topic_presets) ? s.topic_presets.slice() : [],
                custom_topics: String(s.custom_topics || ""),
                max_topics: Number(s.max_topics || 5),
                max_keywords: Number(s.max_keywords || 15),
                custom_keywords: String(s.custom_keywords || ""),
                toxicity_level: String(s.toxicity_level || "medium"),
                intent_categories: Array.isArray(s.intent_categories)
                    ? s.intent_categories.slice()
                    : ["purchase", "question", "complaint", "feedback"],
                custom_intents: String(s.custom_intents || ""),
                event_based: Boolean(s.event_based),
                relevance_filter: Boolean(s.relevance_filter),
                min_confidence_pct: Number(s.min_confidence_pct || 70),
            };
        };

        return {
            create: isCreate,
            isDuplicateDraft,
            activeTab: "main",
            startMode: initialTemplateSlug ? "template" : isDuplicateDraft ? "scratch" : "",
            selectedTemplateSlug: initialTemplateSlug,
            taskTypeCollapsed: Boolean(initialTemplateSlug || isDuplicateDraft),
            wizardStage: initialTemplateSlug || isDuplicateDraft ? 4 : 1,
            taskType: config.taskType || "social",
            includeMedia: Boolean(config.includeMedia),
            selectedModelId: config.selectedModelId ? String(config.selectedModelId) : "",
            thinkingEffort: config.thinkingEffort || "medium",
            selectedPromptVariables: initialVars,
            selectedFocusOptions: initialFocus,
            selectedAnalysisTypes: initialAnalysis,
            visualScope: cloneVisualScope(config.visualScope),
            varsCustomized: !isCreate || Boolean(initialTemplateSlug || isDuplicateDraft),
            variablesOpen: false,
            socialPlatformFilter: "all",
            usagePanelOpen: initialPanelOpen,
            syncPanelOpen: false,
            modelLimitationNote: config.initialLimitationNote || "",
            varWarning: "",
            templates,

            init() {
                this.refreshModels(false);
                this.registerDockProvider();
                const ta = document.getElementById("sc-prompt-text");
                if (ta && ta.value) this.validatePrompt(ta);
                if (this.create) {
                    syncPopoverControl(
                        "sc-task-type-select",
                        this.taskType,
                        taskTypeLabels[this.taskType] || "Мониторинг соцсетей"
                    );
                }
            },

            setTab(tab) {
                this.activeTab = tab;
            },

            toggleUsagePanel() {
                this.usagePanelOpen = !this.usagePanelOpen;
                try {
                    window.sessionStorage.setItem(storageKey, this.usagePanelOpen ? "open" : "closed");
                } catch (_) {
                    // Ignore storage errors in private mode.
                }
            },

            toggleSyncAll(checked) {
                const panel = document.querySelector("[data-scenario-sync-panel]");
                if (!panel) return;
                panel.querySelectorAll('input[name="sync_task_ids"]:not(:disabled)').forEach((cb) => {
                    cb.checked = Boolean(checked);
                });
            },

            chooseStartMode(mode) {
                if (mode === "agent") {
                    const trigger = document.querySelector("[data-ask-agent-trigger]") || document.querySelector("[data-chat-dock-open]");
                    if (trigger) trigger.click();
                    return;
                }
                this.startMode = mode;
                if (mode === "scratch") {
                    this.selectedTemplateSlug = "";
                    this.taskTypeCollapsed = false;
                    this.wizardStage = Math.max(this.wizardStage, 2);
                } else if (mode === "template") {
                    this.wizardStage = Math.max(this.wizardStage, 2);
                }
            },

            chooseTaskType(value) {
                this.onTaskTypeChanged(value);
                this.taskTypeCollapsed = true;
                this.wizardStage = Math.max(this.wizardStage, 4);
            },

            onTaskTypeChanged(value) {
                const next = String(value || "social");
                this.taskType = next;
                syncPopoverControl("sc-task-type-select", next, taskTypeLabels[next] || next);
                const spec = this.currentPromptSpec();
                const allowed = new Set((spec.variables || []).map((v) => v.name));
                if (!this.varsCustomized) {
                    this.selectedPromptVariables = Array.isArray(spec.default_variables)
                        ? spec.default_variables.slice()
                        : [];
                } else {
                    this.selectedPromptVariables = this.selectedPromptVariables.filter((k) => allowed.has(k));
                    if (!this.selectedPromptVariables.length && Array.isArray(spec.default_variables)) {
                        this.selectedPromptVariables = spec.default_variables.slice();
                    }
                }
                if (next !== "social") {
                    const allowedFocus = new Set((spec.focus_options || []).map((f) => f.value));
                    this.selectedFocusOptions = this.selectedFocusOptions.filter((f) => allowedFocus.has(f));
                }
            },

            applyTemplate(slug) {
                const tpl = templates.find((t) => t.slug === slug);
                if (!tpl) return;
                this.selectedTemplateSlug = slug;
                this.startMode = "template";
                this.taskType = tpl.task_type || "social";
                this.taskTypeCollapsed = true;
                this.wizardStage = 4;
                this.includeMedia = Boolean(tpl.include_media);
                this.thinkingEffort = tpl.thinking_effort || "medium";
                this.selectedPromptVariables = Array.isArray(tpl.prompt_variables) ? tpl.prompt_variables.slice() : [];
                this.varsCustomized = true;
                this.selectedFocusOptions = Array.isArray(tpl.scope?.focus_options)
                    ? tpl.scope.focus_options.slice()
                    : [];

                const nameEl = document.getElementById("sc-name");
                if (nameEl) nameEl.value = tpl.name || "";
                const descEl = document.getElementById("sc-desc");
                if (descEl) descEl.value = tpl.description || "";
                const promptEl = document.getElementById("sc-prompt-text");
                if (promptEl) {
                    promptEl.value = tpl.base_prompt || "";
                    this.validatePrompt(promptEl);
                }

                const analysisList = Array.isArray(tpl.analysis_types) ? tpl.analysis_types.slice() : [];
                this.selectedAnalysisTypes = analysisList;
                this.visualScope = cloneVisualScope(tpl.visual_scope);

                syncPopoverControl("sc-task-type-select", this.taskType, taskTypeLabels[this.taskType] || this.taskType);
                this.refreshModels(true);
            },

            templatesForGroup(groupKey) {
                return templates.filter((t) => t.task_type === groupKey);
            },

            currentTaskTypeLabel() {
                return taskTypeLabels[this.taskType] || this.taskType;
            },

            currentTaskTypeDescription() {
                return taskTypeDescriptions[this.taskType] || "";
            },

            currentPromptSpec() {
                return promptSpecs[this.taskType] || promptSpecs.general || {
                    placeholder: "",
                    variables: [],
                    variable_groups: [],
                    default_variables: [],
                    focus_options: [],
                    auto_variable: { name: "text", label: "Текст материалов", hint: "" },
                };
            },

            currentPromptVarGroups() {
                return this.currentPromptSpec().variable_groups || [];
            },

            currentFocusOptions() {
                return this.currentPromptSpec().focus_options || [];
            },

            isPromptVarSelected(key) {
                return this.selectedPromptVariables.includes(key);
            },

            togglePromptVar(key) {
                this.varsCustomized = true;
                if (this.selectedPromptVariables.includes(key)) {
                    this.selectedPromptVariables = this.selectedPromptVariables.filter((k) => k !== key);
                } else {
                    this.selectedPromptVariables = [...this.selectedPromptVariables, key];
                }
            },

            isFocusSelected(val) {
                return this.selectedFocusOptions.includes(val);
            },

            toggleFocus(val) {
                if (this.selectedFocusOptions.includes(val)) {
                    this.selectedFocusOptions = this.selectedFocusOptions.filter((v) => v !== val);
                } else {
                    this.selectedFocusOptions = [...this.selectedFocusOptions, val];
                }
            },

            currentEffortHint() {
                return effortHints[this.thinkingEffort] || "";
            },

            currentEffortLabel() {
                return effortLabels[this.thinkingEffort] || this.thinkingEffort;
            },

            thinkingEffortIndex() {
                const idx = effortOrder.indexOf(this.thinkingEffort);
                return idx >= 0 ? idx : 1;
            },

            setThinkingEffortByIndex(rawIdx) {
                const idx = Math.max(0, Math.min(2, Number(rawIdx)));
                this.thinkingEffort = effortOrder[idx] || "medium";
            },

            isAnalysisSelected(val) {
                return this.selectedAnalysisTypes.includes(val);
            },

            toggleAnalysisType(val, checked) {
                const on = Boolean(checked);
                if (on && !this.selectedAnalysisTypes.includes(val)) {
                    this.selectedAnalysisTypes = [...this.selectedAnalysisTypes, val];
                } else if (!on) {
                    this.selectedAnalysisTypes = this.selectedAnalysisTypes.filter((v) => v !== val);
                }
            },

            isSentimentSelected(val) {
                return this.visualScope.sentiment_categories.includes(val);
            },

            toggleSentiment(val) {
                const cur = this.visualScope.sentiment_categories;
                if (cur.includes(val)) {
                    if (cur.length > 1) {
                        this.visualScope.sentiment_categories = cur.filter((v) => v !== val);
                    }
                } else {
                    this.visualScope.sentiment_categories = [...cur, val];
                }
            },

            isTopicPresetSelected(val) {
                return this.visualScope.topic_presets.includes(val);
            },

            toggleTopicPreset(val) {
                const cur = this.visualScope.topic_presets;
                if (cur.includes(val)) {
                    this.visualScope.topic_presets = cur.filter((v) => v !== val);
                } else {
                    this.visualScope.topic_presets = [...cur, val];
                }
            },

            isIntentSelected(val) {
                return this.visualScope.intent_categories.includes(val);
            },

            toggleIntent(val) {
                const cur = this.visualScope.intent_categories;
                if (cur.includes(val)) {
                    if (cur.length > 1) {
                        this.visualScope.intent_categories = cur.filter((v) => v !== val);
                    }
                } else {
                    this.visualScope.intent_categories = [...cur, val];
                }
            },

            toxicityLevelIndex() {
                const idx = toxicityOrder.indexOf(this.visualScope.toxicity_level);
                return idx >= 0 ? idx : 1;
            },

            setToxicityByIndex(rawIdx) {
                const idx = Math.max(0, Math.min(2, Number(rawIdx)));
                this.visualScope.toxicity_level = toxicityOrder[idx] || "medium";
            },

            currentToxicityLabel() {
                const match = toxicityLevels.find((l) => l.value === this.visualScope.toxicity_level);
                return match ? match.label : "Сбалансированный";
            },

            currentToxicityHint() {
                const match = toxicityLevels.find((l) => l.value === this.visualScope.toxicity_level);
                return match ? match.hint : "";
            },

            currentPlatformSummary() {
                if (this.socialPlatformFilter === "all") {
                    return "Показаны все направления. Метки «VK» подсказывают, какие метрики недоступны в Telegram и MAX.";
                }
                const match = socialPlatforms.find((p) => p.key === this.socialPlatformFilter);
                return match ? match.summary : "";
            },

            isAnalysisDimmed(platforms) {
                if (this.socialPlatformFilter === "all") return false;
                if (this.socialPlatformFilter === "max") return true;
                const list = Array.isArray(platforms)
                    ? platforms
                    : String(platforms || "").split(",").map((s) => s.trim()).filter(Boolean);
                return !list.includes(this.socialPlatformFilter);
            },

            filteredModels() {
                return sortModelsForMode(allModels, this.includeMedia);
            },

            refreshModels(allowSubstitute = true) {
                const ordered = this.filteredModels();
                if (!ordered.length) {
                    this.modelLimitationNote = this.includeMedia
                        ? "Нет доступных активных моделей. Подключите провайдера в разделе «Настройки»."
                        : "";
                    this.syncModelPopover(ordered);
                    return;
                }

                let current = ordered.find((m) => String(m.id) === String(this.selectedModelId));
                let substituted = false;

                if (!current && this.selectedModelId && allowSubstitute) {
                    current = ordered[0];
                    this.selectedModelId = String(current.id);
                    substituted = true;
                } else if (!current && this.selectedModelId) {
                    current = ordered[0];
                    this.selectedModelId = String(current.id);
                    substituted = true;
                }
                const effective = current || ordered[0];

                if (this.includeMedia && effective) {
                    const tier = Number(effective.media_tier || 0);
                    const prefix = substituted ? `Подобрана лучшая доступная модель «${effective.name}». ` : "";
                    if (tier === 0) {
                        this.modelLimitationNote =
                            `${prefix}Нет моделей с поддержкой медиафайлов — используется текстовая модель «${effective.name}», изображения и видео анализироваться не будут.`;
                    } else if (tier === 2) {
                        this.modelLimitationNote =
                            `${prefix}Модель «${effective.name}» анализирует текст и изображения, но не поддерживает видео — видеофайлы будут пропущены.`;
                    } else if (tier === 1) {
                        this.modelLimitationNote =
                            `${prefix}Модель «${effective.name}» анализирует текст и видео, но не поддерживает изображения — изображения будут пропущены.`;
                    } else if (substituted) {
                        this.modelLimitationNote = `Выбранная модель не поддерживает медиа — заменена на «${effective.name}».`;
                    } else {
                        this.modelLimitationNote = "";
                    }
                } else {
                    this.modelLimitationNote = "";
                }

                this.syncModelPopover(ordered);
            },

            syncModelPopover(ordered) {
                const panel = document.getElementById("sc-model-id-popover");
                const trigger = document.getElementById("sc-model-id-trigger");
                const popover = trigger?.closest("[data-popover-select]");
                if (!panel || !popover) return;

                const wanted = String(this.selectedModelId || "");
                const autoLabel = "Автовыбор (лучшая подходящая)";
                panel.replaceChildren();

                const makeOption = (val, text, hint) => {
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.setAttribute("role", "option");
                    btn.dataset.popoverOption = val;
                    btn.setAttribute("aria-selected", val === wanted ? "true" : "false");

                    const labelSpan = document.createElement("span");
                    labelSpan.setAttribute("data-popover-option-label", "");
                    labelSpan.textContent = text;
                    btn.appendChild(labelSpan);

                    if (hint) {
                        const hintSpan = document.createElement("span");
                        hintSpan.setAttribute("data-popover-option-hint", "");
                        hintSpan.className = "text-xs text-slate-600 dark:text-slate-400";
                        hintSpan.textContent = hint;
                        btn.appendChild(hintSpan);
                    }

                    const checkSpan = document.createElement("span");
                    checkSpan.className = "shell-theme-check";
                    checkSpan.setAttribute("aria-hidden", "true");
                    checkSpan.textContent = "✓";
                    btn.appendChild(checkSpan);

                    return btn;
                };

                panel.appendChild(makeOption("", autoLabel, "Автоматический подбор под выбранный режим"));
                ordered.forEach((m) => {
                    panel.appendChild(
                        makeOption(
                            String(m.id),
                            m.name,
                            `${m.source_label} · ${m.capability_label}`
                        )
                    );
                });

                const selectedObj = ordered.find((m) => String(m.id) === wanted);
                syncPopoverControl("sc-model-id", wanted, selectedObj ? selectedObj.name : autoLabel);
            },

            validatePrompt(ta) {
                if (!ta) return;
                const names = Array.from((ta.value || "").matchAll(/\{([^}]+)\}/g))
                    .map((m) => m[1].split(".")[0])
                    .filter((name) => !(name in availableVariables));
                const unique = [...new Set(names)];
                this.varWarning = unique.length
                    ? "Неизвестные переменные: " +
                      unique.map((n) => `{${n}}`).join(", ") +
                      " — они не будут подставлены при анализе."
                    : "";
            },

            collectDraftSnapshot() {
                const name = document.getElementById("sc-name")?.value?.trim() || "";
                const desc = document.getElementById("sc-desc")?.value?.trim() || "";
                const prompt = document.getElementById("sc-prompt-text")?.value?.trim() || "";
                const selectedAnalysis = Array.from(document.querySelectorAll(".analysis-cb:checked")).map(
                    (cb) => cb.dataset.label || cb.value
                );
                const selectedModel = allModels.find((m) => String(m.id) === String(this.selectedModelId));
                const spec = this.currentPromptSpec();
                const varLabelMap = Object.fromEntries((spec.variables || []).map((v) => [v.name, v.label]));
                const chosenVarLabels = this.selectedPromptVariables.map((k) => varLabelMap[k] || k);

                const lines = [
                    `Тип задачи: ${taskTypeLabels[this.taskType] || this.taskType}`,
                    `Название: ${name || "(не указано)"}`,
                    `Описание: ${desc || "(не указано)"}`,
                    `Медиафайлы: ${this.includeMedia ? "включены (текст, фото, видео)" : "только текст"}`,
                    `Глубина размышлений: ${effortLabels[this.thinkingEffort] || this.thinkingEffort}`,
                ];
                if (selectedModel) {
                    lines.push(`Модель: ${selectedModel.name} (${selectedModel.capability_label})`);
                }
                if (this.taskType === "social" && selectedAnalysis.length) {
                    lines.push(`Что анализировать: ${selectedAnalysis.join(", ")}`);
                }
                if (chosenVarLabels.length) {
                    lines.push(`Подключаемые данные: ${chosenVarLabels.join(", ")}`);
                }
                if (prompt) {
                    lines.push(`Текущий промпт:\n${prompt.slice(0, 1500)}`);
                }
                const summary = `${taskTypeLabels[this.taskType] || "Сценарий"} · ${
                    this.includeMedia ? "с медиа" : "только текст"
                }`;
                return {
                    title: name || "Черновик сценария",
                    summary,
                    draftText: lines.join("\n"),
                    suggestions: [
                        {
                            label: "Собери сценарий с нуля",
                            prompt: "Помоги донастроить этот сценарий: предложи название, описание, подходящие параметры и итоговый промпт.",
                        },
                        {
                            label: "Улучши промпт",
                            prompt: "Проверь заполненные параметры сценария и предложи более точный промпт для агента.",
                        },
                    ],
                };
            },

            registerDockProvider() {
                const self = this;
                window.__chatDockDraftContextProvider = () => self.collectDraftSnapshot();
            },
        };
    };
})();
