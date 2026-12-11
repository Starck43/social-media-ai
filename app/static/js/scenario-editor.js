(function () {
    "use strict";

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

    window.scenarioEditor = function scenarioEditor(config) {
        const allModels = Array.isArray(config.models) ? config.models : [];
        const promptSpecs = config.promptSpecs || {};
        const taskTypeLabels = config.taskTypeLabels || {};
        const effortHints = config.effortHints || {};
        const socialPlatforms = config.socialPlatforms || [];
        const availableVariables = config.availableVariables || {};
        const analysisDefaults = config.analysisDefaults || {};
        const allAnalysisTypes = Array.isArray(config.allAnalysisTypes) ? config.allAnalysisTypes : [];
        const storageKey = config.scenarioId ? `scenario.usage.panel.${config.scenarioId}` : "scenario.usage.panel";

        let initialPanelOpen = true;
        try {
            if (window.sessionStorage.getItem(storageKey) === "closed") {
                initialPanelOpen = false;
            }
        } catch (_) {
            initialPanelOpen = true;
        }

        return {
            taskType: config.taskType || "social",
            includeMedia: Boolean(config.includeMedia),
            selectedModelId: config.selectedModelId ? String(config.selectedModelId) : "",
            thinkingEffort: config.thinkingEffort || "medium",
            socialPlatformFilter: "all",
            usagePanelOpen: initialPanelOpen,
            modelLimitationNote: config.initialLimitationNote || "",
            varWarning: "",

            init() {
                this.refreshModels(false);
                this.registerDockProvider();
                const ta = document.getElementById("sc-prompt-text");
                if (ta && ta.value) this.validatePrompt(ta);
            },

            toggleUsagePanel() {
                this.usagePanelOpen = !this.usagePanelOpen;
                try {
                    window.sessionStorage.setItem(storageKey, this.usagePanelOpen ? "open" : "closed");
                } catch (_) {
                    // Ignore private-mode storage denials.
                }
            },

            currentPromptSpec() {
                return promptSpecs[this.taskType] || promptSpecs.general || { placeholder: "", variables: [] };
            },

            currentEffortHint() {
                return effortHints[this.thinkingEffort] || "";
            },

            currentPlatformSummary() {
                if (this.socialPlatformFilter === "all") {
                    return "Показаны все направления. Метки «только VK» подсказывают, какие метрики недоступны в Telegram и MAX.";
                }
                const match = socialPlatforms.find((p) => p.key === this.socialPlatformFilter);
                return match ? match.summary : "";
            },

            isAnalysisDimmed(platforms) {
                if (this.socialPlatformFilter === "all") return false;
                if (this.socialPlatformFilter === "max") return true;
                return !Array.isArray(platforms) || !platforms.includes(this.socialPlatformFilter);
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
                    this.syncSelectElement(ordered);
                    return;
                }

                let current = ordered.find((m) => String(m.id) === String(this.selectedModelId));
                let substituted = false;

                if (!current && this.selectedModelId) {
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

                this.syncSelectElement(ordered);
            },

            syncSelectElement(ordered) {
                const select = document.getElementById("sc-model-id");
                if (!select) return;
                const wanted = String(this.selectedModelId || "");
                select.replaceChildren();
                const autoOpt = document.createElement("option");
                autoOpt.value = "";
                autoOpt.textContent = "Автовыбор (лучшая подходящая)";
                select.appendChild(autoOpt);
                ordered.forEach((m) => {
                    const opt = document.createElement("option");
                    opt.value = String(m.id);
                    opt.textContent = `${m.name} · ${m.source_label} · ${m.capability_label}`;
                    select.appendChild(opt);
                });
                select.value = wanted;
            },

            insertVariable(varName) {
                const ta = document.getElementById("sc-prompt-text");
                if (!ta || !varName) return;
                const token = `{${varName}}`;
                const start = ta.selectionStart ?? ta.value.length;
                const end = ta.selectionEnd ?? ta.value.length;
                ta.value = ta.value.slice(0, start) + token + ta.value.slice(end);
                ta.focus();
                ta.setSelectionRange(start + token.length, start + token.length);
                this.validatePrompt(ta);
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

            rebuildScope() {
                const ta = document.getElementById("scope-input");
                if (!ta) return;
                let scope = {};
                try {
                    scope = JSON.parse(ta.value || "{}");
                } catch (_) {
                    scope = {};
                }
                const selected = Array.from(document.querySelectorAll(".analysis-cb:checked")).map((cb) => cb.value);
                allAnalysisTypes.forEach((type) => {
                    if (!selected.includes(type)) delete scope[type];
                });
                selected.forEach((type) => {
                    if (scope[type] === undefined && analysisDefaults[type]) {
                        scope[type] = JSON.parse(JSON.stringify(analysisDefaults[type]));
                    }
                });
                ta.value = JSON.stringify(scope, null, 2);
            },

            collectDraftSnapshot() {
                const name = document.getElementById("sc-name")?.value?.trim() || "";
                const desc = document.getElementById("sc-desc")?.value?.trim() || "";
                const prompt = document.getElementById("sc-prompt-text")?.value?.trim() || "";
                const selectedAnalysis = Array.from(document.querySelectorAll(".analysis-cb:checked")).map(
                    (cb) => cb.dataset.label || cb.value
                );
                const selectedModel = allModels.find((m) => String(m.id) === String(this.selectedModelId));
                const lines = [
                    `Тип задачи: ${taskTypeLabels[this.taskType] || this.taskType}`,
                    `Название: ${name || "(не указано)"}`,
                    `Описание: ${desc || "(не указано)"}`,
                    `Медиафайлы: ${this.includeMedia ? "включены (текст, фото, видео)" : "только текст"}`,
                    `Глубина размышлений: ${this.thinkingEffort}`,
                ];
                if (selectedModel) {
                    lines.push(`Модель: ${selectedModel.name} (${selectedModel.capability_label})`);
                }
                if (this.taskType === "social" && selectedAnalysis.length) {
                    lines.push(`Что анализировать: ${selectedAnalysis.join(", ")}`);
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
