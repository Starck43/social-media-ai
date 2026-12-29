(() => {
    const grid = document.querySelector("[data-task-workspace-grid]");
    if (!grid) return;
    const sidebar = grid.querySelector("[data-methodology-sidebar]");
    const settings = grid.querySelector("[data-type-sidebar]");
    const root = grid.closest("[data-task-card]");
    const taskId = root?.dataset.taskCard;
    const context = grid.querySelector("[data-task-context-panel]");
    const contextToggle = document.querySelector("[data-task-context-toggle]");
    const contexts = [...grid.querySelectorAll("[data-task-context-tab]")];
    const embedded = window.self !== window.top;
    let contextHosted = false;
    const wide = window.matchMedia("(min-width: 64rem)");
    const panels = new Map();
    let active = null;
    let returnFocus = null;
    let tab = root.querySelector("[data-hub-tab-pane]:not([hidden])")?.dataset.hubTabPane;
    const tabContent = () => contexts.find(section =>
        section.dataset.taskContextTab === (tab === "agent" ? "chat" : tab));
    const desiredPanel = () => (tab === "edit" && (sidebar || settings)) || (tabContent() && context) || null;
    const panelTitle = panel => panel === context
        ? tabContent()?.dataset.title
        : panel?.querySelector(".task-methodology-head h2")?.textContent.trim();

    function focusVisible(target) {
        if (!target?.getClientRects().length || target.matches(":disabled")) return false;
        target.focus({ preventScroll: true });
        return true;
    }

    function restoreFocus() {
        const opener = returnFocus;
        returnFocus = null;
        if (contextHosted && opener === contextToggle) {
            window.parent.postMessage({ type: "task-editor-context-focus" }, window.location.origin);
            return true;
        }
        return focusVisible(opener) || focusVisible(contextToggle)
            || focusVisible(root.querySelector('[data-hub-tab-btn][aria-selected="true"]'));
    }

    function syncLayer(panel) {
        const layer = panel.closest("dialog");
        if (layer.open && (panel.hidden || layer.matches(":modal") === wide.matches)) layer.close();
        if (panel.hidden || layer.open) return;
        if (wide.matches) layer.open = true;
        else layer.showModal();
    }

    function scrollPanelToTop(panel) {
        if (!panel) return;
        const dialog = panel.closest("dialog");
        if (dialog) dialog.scrollTop = 0;
        panel.scrollTop = 0;
        const body = panel.querySelector(".task-methodology-body, [data-notes-list]");
        if (body) body.scrollTop = 0;
        if (wide.matches || !dialog?.matches(":modal")) {
            window.scrollTo({ top: 0, behavior: "instant" });
            document.querySelector(".shell-content")?.scrollTo?.({ top: 0, behavior: "instant" });
        }
    }

    function showPanel(next, userAction = true, settled = false, afterClose) {
        const previous = active;
        if (!next && previous && userAction && !settled) {
            previous.classList.add("ui-panel-motion", "ui-panel-away");
            const transitions = previous.getAnimations();
            if (transitions.length) {
                Promise.allSettled(transitions.map(animation => animation.finished)).then(() => {
                    if (active === previous && previous.classList.contains("ui-panel-away")) {
                        showPanel(null, true, true, afterClose);
                    }
                });
                return;
            }
        }
        previous?.classList.remove("ui-panel-away");
        if (previous && previous === sidebar && previous !== next) {
            sidebar.dispatchEvent(new Event("instruction:discard"));
        }
        if (previous && previous !== next) previous.dispatchEvent(new Event("task-context:hidden"));
        active = next;
        grid.classList.toggle("has-open-sidebar", !!active);
        for (const [panel, toggle] of panels) {
            panel.hidden = panel !== active;
            toggle?.setAttribute("aria-expanded", String(!panel.hidden));
            if (panel.hidden) syncLayer(panel);
        }
        if (contextToggle) {
            const target = active || desiredPanel();
            const title = panelTitle(target);
            const label = title ? (active ? "Скрыть: " : "Открыть: ") + title : "";
            contextToggle.hidden = contextHosted || !target;
            contextToggle.setAttribute("aria-controls", target?.closest("dialog").id || "task-tab-context");
            contextToggle.setAttribute("aria-expanded", String(Boolean(active)));
            if (label) {
                contextToggle.setAttribute("aria-label", label);
                contextToggle.title = label;
            }
            if (embedded) {
                window.parent.postMessage(
                    {
                        type: "task-editor-context",
                        visible: Boolean(target),
                        expanded: Boolean(active),
                        label: label || contextToggle.getAttribute("aria-label") || "",
                        title: label || contextToggle.title || "",
                    },
                    window.location.origin
                );
            }
        }
        if (active) {
            if (userAction && active !== previous) active.classList.add("ui-panel-motion", "ui-panel-away");
            syncLayer(active);
            if (active.classList.contains("ui-panel-away")) {
                active.getBoundingClientRect(); // Start the shared transition after entering the grid/top layer.
                active.classList.remove("ui-panel-away");
            }
        }
        if (embedded) {
            window.parent.postMessage({ type: "task-editor-instructions", open: !!active }, window.location.origin);
        }
        if (!userAction) return;
        if (active) {
            scrollPanelToTop(active);
            focusVisible(active.querySelector(".ui-sidebar-close"));
        } else {
            restoreFocus();
            afterClose?.();
        }
    }

    function register(panel, toggle, onOpen, { keepHidden = false } = {}) {
        if (!panel.closest("dialog").id) panel.closest("dialog").id = panel.id + "-layer";
        panels.set(panel, toggle);
        if (toggle && panel !== context) {
            if (!keepHidden) toggle.hidden = false;
            toggle.addEventListener("click", () => {
                if (active === panel) {
                    showPanel(null);
                    return;
                }
                if (panel === settings && tab !== "edit") grid.querySelector('[data-hub-tab-btn="edit"]')?.click();
                returnFocus = toggle;
                showPanel(panel);
                onOpen?.();
            });
        }
        panel.querySelectorAll("[data-methodology-close], [data-type-close], [data-task-context-close]").forEach(button => {
            button.addEventListener("click", () => showPanel(null));
        });
        panel.closest("dialog").addEventListener("cancel", event => {
            event.preventDefault();
            showPanel(null);
        });
    }

    if (sidebar) register(sidebar, grid.querySelector("[data-methodology-toggle]"));
    if (settings) {
        // Keep the original controls, owner and listeners, including validity,
        // FormData and the task's existing dirty-state/optimistic-lock checks.
        const fields = grid.querySelector("[data-inline-social-fields], [data-folder-panel]");
        const fallback = grid.querySelector("[data-folder-fallback]");
        if (fallback) fallback.hidden = true;
        const form = fields.closest("form");
        fields.querySelectorAll("input, select, textarea, button").forEach(control => {
            control.setAttribute("form", form.id);
        });
        settings.querySelector("[data-type-fields]").prepend(fields);
        form.dispatchEvent(new Event("task-fields-docked"));
        const typeSaveBtn = settings.querySelector("[data-type-save-btn]");
        if (typeSaveBtn) {
            const fieldNames = () => new Set(
                [...fields.querySelectorAll("[name]")].map(el => el.getAttribute("name")).filter(Boolean)
            );
            const typeSnapshot = () => {
                const names = fieldNames();
                return JSON.stringify([...new FormData(form)]
                    .filter(([name]) => names.has(name))
                    .map(([name, value]) => [name, String(value).trim()]));
            };
            const typeBaseline = typeSnapshot();
            const syncTypeDirty = () => {
                typeSaveBtn.disabled = Boolean(form.dataset.collectionError) || typeSnapshot() === typeBaseline;
            };
            fields.addEventListener("input", syncTypeDirty);
            fields.addEventListener("change", syncTypeDirty);
            fields.addEventListener("click", () => queueMicrotask(syncTypeDirty));
            window.addEventListener("pageshow", syncTypeDirty);
            syncTypeDirty();
        }
        const limits = settings.querySelector("[data-search-settings]");
        limits?.addEventListener("submit", async event => {
            event.preventDefault();
            const result = limits.querySelector("[data-search-settings-result]");
            const submit = limits.querySelector('button[type="submit"]');
            if (submit.disabled) return;
            submit.disabled = true;
            result.textContent = "Сохраняем…";
            try {
                const response = await fetch(limits.action, {
                    method: "POST", body: new FormData(limits), credentials: "same-origin",
                    headers: {Accept: "application/json"}, redirect: "error",
                });
                if (!response.ok || !(await response.json()).ok) throw new Error("settings_changed");
                result.textContent = "Лимиты сохранены.";
            } catch (_) {
                result.textContent = "Не удалось сохранить лимиты. Проверьте значения и состояние поиска.";
            } finally {
                submit.disabled = false;
            }
        });
        register(settings, grid.querySelector("[data-type-toggle]"));
        const hash = window.location.hash;
        const settingsTarget = hash === "#task-query-editor" && !root.querySelector("#task-query-editor")
            ? "task-queries" : hash.slice(1);
        if (tab === "edit" && ["task-queries", "task-search-options"].includes(settingsTarget) && settings.querySelector("#" + settingsTarget)) {
            requestAnimationFrame(() => {
                showPanel(settings);
                const target = document.getElementById(settingsTarget);
                if (target?.matches("details")) target.open = true;
                jumpTo(target?.id);
            });
        }
        fields.addEventListener("invalid", () => {
            if (active !== settings) showPanel(settings);
        }, true);
        grid.querySelectorAll('[data-hub-tab-btn]:not([data-hub-tab-btn="edit"])').forEach(button => {
            button.addEventListener("click", () => {
                if (active === settings) showPanel(null, false);
            });
        });

    }

    if (context) register(context, contextToggle);
    const toggleContextPanel = () => {
        if (active) showPanel(null);
        else if (desiredPanel()) {
            returnFocus = contextToggle;
            showPanel(desiredPanel());
        }
    };
    contextToggle?.addEventListener("click", toggleContextPanel);
    if (embedded) {
        window.addEventListener("message", event => {
            if (event.origin !== window.location.origin || event.source !== window.parent) return;
            if (event.data?.type === "task-editor-context-hosted") {
                contextHosted = true;
                if (contextToggle) contextToggle.hidden = true;
            } else if (event.data?.type === "task-editor-context-toggle") {
                toggleContextPanel();
            }
        });
    }

    function syncTab() {
        const content = tabContent();
        for (const section of contexts) section.hidden = section !== content;
        const title = context?.querySelector("#task-tab-context-title");
        if (title) title.textContent = content?.dataset.title || "";
        showPanel(null, false);
    }
    function jumpTo(id) {
        const target = document.getElementById(id);
        if (!target?.getClientRects().length || !root.contains(target)) return;
        target.setAttribute("tabindex", "-1");
        target.focus({ preventScroll: true });
        target.scrollIntoView({ block: "nearest" });
    }
    root.addEventListener("task-editor:tab-change", event => {
        const closeToTab = Boolean(active && active.contains(document.activeElement));
        const target = event.detail.target;
        tab = event.detail.tab;
        syncTab();
        returnFocus = null;
        if (target) jumpTo(target);
        else if (closeToTab) focusVisible(root.querySelector('[data-hub-tab-btn][aria-selected="true"]'));
    });
    context?.addEventListener("click", event => {
        const filter = event.target.closest("[data-task-results-filter]");
        const panel = root.querySelector("[data-task-results-panel]");
        if (!filter || !panel || tab !== "results" || active !== context) return;
        const apply = () => {
            if (tab !== "results") return;
            panel.dispatchEvent(new CustomEvent("task-results:load", {
                bubbles: true,
                detail: { runId: filter.dataset.taskResultsFilter },
            }));
        };
        if (wide.matches) apply();
        else showPanel(null, true, false, apply);
    });
    root.addEventListener("task-results:filter-applied", event => {
        for (const button of context?.querySelectorAll("[data-task-results-filter]") || []) {
            button.setAttribute("aria-pressed", String(button.dataset.taskResultsFilter === event.detail.runId));
        }
    });
    const dockJsonEl = root.querySelector("[data-dock-context-data]");
    let taskDockData = null;
    try { taskDockData = dockJsonEl ? JSON.parse(dockJsonEl.textContent) : null; } catch (_) { /* No data. */ }
    const canSendTaskSuggestions = Boolean(
        taskDockData?.task_chat_authorized === true &&
        taskDockData.context_id === "task:" + taskId &&
        taskDockData.boundary === "cloud" &&
        Array.isArray(taskDockData.suggestions) &&
        taskDockData.suggestions.length
    );
    const chatFrame = root.querySelector("[data-hub-agent-frame]");
    const pushSuggestionsToFrame = () => {
        if (!canSendTaskSuggestions || !chatFrame?.hasAttribute("src")) return;
        chatFrame.contentWindow?.postMessage(
            { type: "task-chat:set-suggestions", taskId, suggestions: taskDockData.suggestions },
            location.origin
        );
    };
    if (chatFrame && canSendTaskSuggestions) {
        chatFrame.addEventListener("load", pushSuggestionsToFrame);
        if (chatFrame.contentDocument?.readyState === "complete") pushSuggestionsToFrame();
    }
    if (chatFrame) {
        const announceResourceHost = () => {
            if (!chatFrame.hasAttribute("src")) return;
            chatFrame.contentWindow?.postMessage(
                { type: "task-chat:resource-host-ready", taskId: Number(taskId), operations: ["disk.list_folder"] },
                location.origin
            );
        };
        chatFrame.addEventListener("load", announceResourceHost);
        if (chatFrame.contentDocument?.readyState === "complete") announceResourceHost();
        window.addEventListener("message", event => {
            if (event.origin !== location.origin || event.source !== chatFrame.contentWindow) return;
            if (event.data?.type === "task-chat:probe-resource-host") {
                if (Number(event.data.taskId) === Number(taskId)) announceResourceHost();
                return;
            }
            if (event.data?.type !== "task-chat:open-resource-picker") return;
            if (Number(event.data.taskId) !== Number(taskId) || event.data.operation !== "disk.list_folder") return;
            const control = grid.querySelector('[data-task-resource-open="disk.list_folder"]');
            if (control) {
                grid.querySelector('[data-hub-tab-btn="edit"]')?.click();
                if (control.getAttribute("aria-expanded") !== "true") control.click();
                return;
            }
            const suffix = embedded ? "&embedded=1" : "";
            location.assign(`/web/tasks/${taskId}/automation?step=documents${suffix}`);
        });
    }
    const questions = context?.querySelector("[data-task-chat-suggestions]");
    if (questions && canSendTaskSuggestions) {
        questions.dispatchEvent(new CustomEvent("task-chat:questions-mount", {
            bubbles: true,
            detail: {
                suggestions: taskDockData.suggestions,
                onSelect(text) {
                    const frame = root.querySelector("[data-hub-tab-pane]:not([hidden]) [data-hub-agent-frame]");
                    if (!frame?.hasAttribute("src")) return;
                    const send = () => {
                        if (!frame.closest("[data-hub-tab-pane]").hidden) {
                            frame.contentWindow?.postMessage({ type: "task-chat:draft-question", taskId, text }, location.origin);
                        }
                    };
                    const draftQuestion = () => {
                        if (frame.contentDocument?.readyState === "complete") send();
                        else frame.addEventListener("load", send, { once: true });
                    };
                    if (!wide.matches) showPanel(null, true, false, draftQuestion);
                    else draftQuestion();
                },
            },
        }));
    }
    syncTab();

    const notes = grid.querySelector("[data-notes-panel]");
    if (notes) {
        const MAX_ATTACH_BYTES = 5 * 1024 * 1024;
        const MAX_ATTACH_COUNT = 10;
        const form = grid.querySelector("[data-note-form]");
        const formFileInput = grid.querySelector("[data-note-form-file-input]");
        const formFileList = form.querySelector("[data-note-form-files]");
        const formSizeHint = form.querySelector("[data-note-form-size]");
        const opener = grid.querySelector("[data-notes-open]");
        const submit = form.querySelector('[type="submit"]');
        const error = form.querySelector('[role="alert"]');
        const list = notes.querySelector("[data-notes-list]");
        const status = notes.querySelector("[data-notes-status]");
        const older = notes.querySelector("[data-notes-older]");
        const latest = notes.querySelector("[data-notes-latest]");
        const notesFooter = notes.querySelector("[data-notes-footer]");
        const newNoteBtn = notes.querySelector("[data-note-new]");
        const template = notes.querySelector("[data-note-template]");
        const editor = notes.querySelector("[data-note-editor]");
        const draftBody = editor.querySelector("[data-note-editor-body]");
        const draftTitle = editor.querySelector("[data-note-editor-title]");
        const draftPreview = editor.querySelector("[data-note-editor-preview]");
        const draftSubmit = editor.querySelector("[data-note-editor-submit]");
        const draftCancel = editor.querySelector("[data-note-editor-cancel]");
        const draftFileInput = editor.querySelector("[data-note-editor-files]");
        const draftFilesWrap = editor.querySelector("[data-note-editor-files-wrap]");
        const draftExistingList = editor.querySelector("[data-note-editor-existing]");
        const draftPickedList = editor.querySelector("[data-note-editor-picked]");
        const draftSizeHint = editor.querySelector("[data-note-editor-size]");
        const draftError = editor.querySelector("[data-note-editor-error]");
        const draftTeamWrap = editor.querySelector("[data-note-editor-team-wrap]");
        const draftTeamToggle = editor.querySelector("[data-note-editor-team]");
        let generation = 0;
        let noteBusy = false;
        let draft = null;
        let formFiles = [];
        const previewUrls = new WeakMap();
        register(notes, opener, () => loadHistory(), { keepHidden: true });
        notes.addEventListener("task-context:hidden", () => {
            clearHistory();
        });

        function formatBytes(bytes) {
            if (bytes < 1024) return `${bytes} Б`;
            if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10240 ? 1 : 0)} КБ`;
            return `${(bytes / (1024 * 1024)).toFixed(2).replace(/\.?0+$/, "")} МБ`;
        }

        const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif)$/i;
        function isImageMeta(contentType, filename) {
            const mime = String(contentType || "").toLowerCase();
            if (mime === "image/png" || mime === "image/jpeg" || mime === "image/webp" || mime === "image/gif") return true;
            return IMAGE_EXT_RE.test(String(filename || ""));
        }

        function fileExtLabel(filename) {
            const name = String(filename || "");
            const idx = name.lastIndexOf(".");
            if (idx > 0 && idx < name.length - 1) return name.slice(idx + 1, idx + 5).toUpperCase();
            return "FILE";
        }

        function revokeListUrls(listEl) {
            const urls = previewUrls.get(listEl);
            if (!urls) return;
            urls.forEach(u => URL.revokeObjectURL(u));
            previewUrls.delete(listEl);
        }

        function createFileTile({ filename, sizeBytes, isImage, thumbUrl, downloadUrl, onRemove, removeLabel }) {
            const li = document.createElement("li");
            li.className = "task-note-tile";
            const tooltip = `${filename} (${formatBytes(sizeBytes || 0)})`;
            const body = downloadUrl ? document.createElement("a") : document.createElement("div");
            body.className = isImage ? "task-note-tile-body task-note-tile-body--image" : "task-note-tile-body";
            body.title = tooltip;
            if (downloadUrl) {
                body.href = downloadUrl;
                body.setAttribute("download", filename || "");
                body.setAttribute("aria-label", `Скачать ${filename}`);
            }
            if (isImage && thumbUrl) {
                const img = document.createElement("img");
                img.className = "task-note-tile-thumb";
                img.src = thumbUrl;
                img.alt = filename || "Изображение";
                img.loading = "lazy";
                body.append(img);
            } else {
                const iconWrap = document.createElement("span");
                iconWrap.className = "task-note-tile-doc-icon";
                iconWrap.setAttribute("aria-hidden", "true");
                iconWrap.innerHTML = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3h10l4 4v14H5zM14 3v5h5M8 12h8m-8 4h8"/></svg>';
                const ext = document.createElement("span");
                ext.className = "task-note-tile-ext";
                ext.textContent = fileExtLabel(filename);
                body.append(iconWrap, ext);
            }
            li.append(body);
            if (typeof onRemove === "function") {
                const removeBtn = document.createElement("button");
                removeBtn.type = "button";
                removeBtn.className = "task-note-tile-remove";
                removeBtn.setAttribute("aria-label", removeLabel || `Удалить файл ${filename}`);
                removeBtn.title = "Удалить файл";
                removeBtn.textContent = "×";
                removeBtn.addEventListener("click", event => {
                    event.preventDefault();
                    event.stopPropagation();
                    onRemove();
                });
                li.append(removeBtn);
            }
            return li;
        }

        function setSizeHint(el, totalBytes) {
            if (!el) return;
            el.textContent = totalBytes > 0 ? `${formatBytes(totalBytes)} / 5 МБ` : "до 5 МБ";
            el.classList.toggle("is-over", totalBytes > MAX_ATTACH_BYTES);
        }

        function appendPickedFiles(targetList, incomingFiles, existingCount, existingBytes, errorEl) {
            if (errorEl) {
                errorEl.hidden = true;
                errorEl.textContent = "";
            }
            let totalCount = existingCount + targetList.length;
            let totalBytes = existingBytes + targetList.reduce((sum, f) => sum + (f.size || 0), 0);
            for (const file of Array.from(incomingFiles || [])) {
                if (file.size === 0) {
                    if (errorEl) {
                        errorEl.textContent = `Файл «${file.name}» пустой.`;
                        errorEl.hidden = false;
                    }
                    continue;
                }
                if (totalCount + 1 > MAX_ATTACH_COUNT) {
                    if (errorEl) {
                        errorEl.textContent = `Можно прикрепить не более ${MAX_ATTACH_COUNT} файлов к одной заметке.`;
                        errorEl.hidden = false;
                    }
                    break;
                }
                if (totalBytes + file.size > MAX_ATTACH_BYTES) {
                    if (errorEl) {
                        errorEl.textContent = "Суммарный размер файлов не должен превышать 5 МБ.";
                        errorEl.hidden = false;
                    }
                    continue;
                }
                targetList.push(file);
                totalCount += 1;
                totalBytes += file.size;
            }
        }

        function renderPickedList(listEl, files, onRemove) {
            if (!listEl) return;
            revokeListUrls(listEl);
            listEl.replaceChildren();
            const createdUrls = [];
            files.forEach((file, index) => {
                const img = isImageMeta(file.type, file.name);
                let thumbUrl = null;
                if (img && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
                    thumbUrl = URL.createObjectURL(file);
                    createdUrls.push(thumbUrl);
                }
                listEl.append(createFileTile({
                    filename: file.name,
                    sizeBytes: file.size,
                    isImage: img,
                    thumbUrl,
                    onRemove: () => onRemove(index),
                    removeLabel: `Убрать файл ${file.name}`,
                }));
            });
            if (createdUrls.length) previewUrls.set(listEl, createdUrls);
            listEl.hidden = files.length === 0;
        }

        function renderFormFiles() {
            renderPickedList(formFileList, formFiles, idx => {
                formFiles.splice(idx, 1);
                if (error) error.hidden = true;
                renderFormFiles();
            });
            const total = formFiles.reduce((sum, f) => sum + (f.size || 0), 0);
            setSizeHint(formSizeHint, total);
        }

        let pasteSeq = 0;
        function normalizePastedFile(file) {
            const rawName = String(file.name || "").trim();
            const mime = String(file.type || "").toLowerCase();
            if (rawName && !/^(image|blob|clipboard)(\.[a-z0-9]+)?$/i.test(rawName)) {
                return file;
            }
            const extMap = {
                "image/png": "png",
                "image/jpeg": "jpg",
                "image/webp": "webp",
                "image/gif": "gif",
                "application/pdf": "pdf",
                "text/plain": "txt",
            };
            const rawExt = rawName.includes(".") ? rawName.split(".").pop().toLowerCase() : "";
            const ext = extMap[mime] || rawExt || "png";
            const now = new Date();
            const pad = n => String(n).padStart(2, "0");
            const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
            pasteSeq = (pasteSeq + 1) % 1000;
            const prefix = mime.startsWith("image/") || !mime ? "screenshot" : "pasted-file";
            const generated = pasteSeq > 1 ? `${prefix}-${stamp}-${pasteSeq}.${ext}` : `${prefix}-${stamp}.${ext}`;
            try {
                return new File([file], generated, {
                    type: file.type || (ext === "png" ? "image/png" : "application/octet-stream"),
                    lastModified: file.lastModified || Date.now(),
                });
            } catch (_) {
                return file;
            }
        }

        function extractPastedFiles(event) {
            const cd = event?.clipboardData;
            if (!cd) return [];
            let rawFiles = Array.from(cd.files || []).filter(Boolean);
            if (!rawFiles.length && cd.items) {
                rawFiles = Array.from(cd.items)
                    .filter(item => item.kind === "file")
                    .map(item => item.getAsFile())
                    .filter(Boolean);
            }
            if (!rawFiles.length) return [];
            const plain = cd.getData ? (cd.getData("text/plain") || "") : "";
            const html = cd.getData ? (cd.getData("text/html") || "") : "";
            if (plain.trim()) {
                const names = rawFiles.map(f => String(f.name || "").trim()).filter(Boolean);
                const isFinderNames = names.length > 0
                    && plain.trim().split(/\r?\n/).every(line => names.includes(line.trim()));
                const allImages = rawFiles.every(f => String(f.type || "").toLowerCase().startsWith("image/"));
                if (!isFinderNames && allImages && (!html || !/<img\b/i.test(html))) {
                    return [];
                }
            }
            return rawFiles.map(normalizePastedFile);
        }

        if (formFileInput) {
            formFileInput.addEventListener("change", () => {
                appendPickedFiles(formFiles, formFileInput.files, 0, 0, error);
                formFileInput.value = "";
                renderFormFiles();
            });
        }

        form.addEventListener("paste", event => {
            if (submit.disabled || noteBusy) return;
            const pasted = extractPastedFiles(event);
            if (!pasted.length) return;
            event.preventDefault();
            appendPickedFiles(formFiles, pasted, 0, 0, error);
            renderFormFiles();
        });

        function draftExistingKept() {
            if (!draft?.existingAttachments) return [];
            return draft.existingAttachments.filter(att => !draft.removedIds.has(att.id));
        }

        function renderDraftFiles() {
            if (!draft) {
                if (draftExistingList) {
                    draftExistingList.replaceChildren();
                    draftExistingList.hidden = true;
                }
                if (draftPickedList) {
                    revokeListUrls(draftPickedList);
                    draftPickedList.replaceChildren();
                    draftPickedList.hidden = true;
                }
                if (draftFilesWrap) draftFilesWrap.hidden = true;
                setSizeHint(draftSizeHint, 0);
                return;
            }
            const kept = draftExistingKept();
            if (draftExistingList) {
                draftExistingList.replaceChildren();
                kept.forEach(att => {
                    const img = isImageMeta(att.content_type, att.filename);
                    const thumbUrl = img && att.url ? `${att.url}${att.url.includes("?") ? "&" : "?"}inline=1` : null;
                    draftExistingList.append(createFileTile({
                        filename: att.filename,
                        sizeBytes: att.size_bytes,
                        isImage: img,
                        thumbUrl,
                        onRemove: () => {
                            draft.removedIds.add(att.id);
                            if (draftError) draftError.hidden = true;
                            renderDraftFiles();
                        },
                        removeLabel: `Удалить вложение ${att.filename}`,
                    }));
                });
                draftExistingList.hidden = kept.length === 0;
            }
            renderPickedList(draftPickedList, draft.files, idx => {
                draft.files.splice(idx, 1);
                if (draftError) draftError.hidden = true;
                renderDraftFiles();
            });
            if (draftFilesWrap) draftFilesWrap.hidden = kept.length === 0 && draft.files.length === 0;
            const total =
                kept.reduce((sum, att) => sum + (att.size_bytes || 0), 0)
                + draft.files.reduce((sum, f) => sum + (f.size || 0), 0);
            setSizeHint(draftSizeHint, total);
        }

        if (draftFileInput) {
            draftFileInput.addEventListener("change", () => {
                if (!draft) return;
                const kept = draftExistingKept();
                const keptBytes = kept.reduce((sum, att) => sum + (att.size_bytes || 0), 0);
                appendPickedFiles(draft.files, draftFileInput.files, kept.length, keptBytes, draftError);
                draftFileInput.value = "";
                renderDraftFiles();
            });
        }

        editor.addEventListener("paste", event => {
            if (!draft || noteBusy) return;
            const pasted = extractPastedFiles(event);
            if (!pasted.length) return;
            event.preventDefault();
            const kept = draftExistingKept();
            const keptBytes = kept.reduce((sum, att) => sum + (att.size_bytes || 0), 0);
            appendPickedFiles(draft.files, pasted, kept.length, keptBytes, draftError);
            renderDraftFiles();
        });

        function parkEditor() {
            list.querySelectorAll(".task-note.is-editing").forEach(el => el.classList.remove("is-editing"));
            if (notesFooter && editor.parentElement !== notes) {
                notesFooter.after(editor);
            }
        }

        function hideDraft() {
            parkEditor();
            editor.hidden = true;
            editor.classList.remove("task-note-editor--inline");
            editor.reset();
            draftPreview.textContent = "";
            draftPreview.hidden = true;
            if (draftError) {
                draftError.textContent = "";
                draftError.hidden = true;
            }
            if (draftTeamWrap) draftTeamWrap.hidden = true;
            if (newNoteBtn) newNoteBtn.hidden = false;
            if (draftExistingList) {
                draftExistingList.replaceChildren();
                draftExistingList.hidden = true;
            }
            if (draftPickedList) {
                revokeListUrls(draftPickedList);
                draftPickedList.replaceChildren();
                draftPickedList.hidden = true;
            }
            if (draftFilesWrap) draftFilesWrap.hidden = true;
            setSizeHint(draftSizeHint, 0);
            if (draft) draft.trigger = null;
        }

        const isDirty = () =>
            Boolean(
                draft
                && (draft.body !== draft.original
                    || (draft.files && draft.files.length > 0)
                    || (draft.removedIds && draft.removedIds.size > 0))
            );
        async function confirmDiscard() {
            if (!isDirty()) return true;
            if (typeof globalThis.uiConfirm !== "function") return false;
            const current = draft;
            const token = generation;
            const confirmed = await globalThis.uiConfirm({
                title: "Отменить черновик?",
                message: "Несохранённый текст будет потерян.",
                label: "Удалить черновик",
            });
            return confirmed && active === notes && token === generation && draft === current && !noteBusy;
        }

        function cancelDraft(restore = false) {
            const trigger = draft?.trigger;
            draft = null;
            hideDraft();
            if (restore && trigger?.isConnected) trigger.focus();
        }

        function showDraft(item, trigger) {
            const { mode, body } = draft;
            parkEditor();
            draft.trigger = trigger;
            draft.ready = true;
            if (draftError) {
                draftError.textContent = "";
                draftError.hidden = true;
            }
            if (mode === "edit") {
                const row = item
                    ? Array.from(list.children).find(entry => entry.dataset.noteId === item.id)
                    : null;
                draftTitle.textContent = "Изменить заметку";
                draftPreview.textContent = "";
                draftPreview.hidden = true;
                draftSubmit.textContent = "Сохранить изменения";
                if (draftTeamWrap) draftTeamWrap.hidden = true;
                if (newNoteBtn) newNoteBtn.hidden = false;
                if (row) {
                    row.classList.add("is-editing");
                    row.append(editor);
                    editor.classList.add("task-note-editor--inline");
                }
            } else if (mode === "reply") {
                draftTitle.textContent = item.team ? "Ответ для команды" : "Ответ в личных заметках";
                const excerpt = (item.body || "").replace(/\s+/g, " ").trim().slice(0, 120) || "Вложение";
                draftPreview.textContent = excerpt;
                draftPreview.hidden = false;
                draftSubmit.textContent = "Отправить ответ";
                if (draftTeamWrap) draftTeamWrap.hidden = true;
                if (newNoteBtn) newNoteBtn.hidden = false;
                editor.classList.remove("task-note-editor--inline");
                if (notesFooter) notesFooter.after(editor);
            } else {
                draftTitle.textContent = "Новая заметка";
                draftPreview.textContent = "";
                draftPreview.hidden = true;
                draftSubmit.textContent = "Отправить";
                if (draftTeamWrap) draftTeamWrap.hidden = false;
                if (draftTeamToggle) draftTeamToggle.checked = Boolean(draft.team);
                if (newNoteBtn) newNoteBtn.hidden = true;
                editor.classList.remove("task-note-editor--inline");
                if (notesFooter) notesFooter.after(editor);
            }
            draftBody.value = body;
            editor.hidden = false;
            renderDraftFiles();
            editor.scrollIntoView({ block: "nearest" });
        }

        async function beginDraft(item, mode, trigger) {
            if (noteBusy || active !== notes) return;
            const targetId = item ? item.id : null;
            if (draft && draft.id === targetId && draft.mode === mode && draft.ready) {
                draftBody.focus();
                return;
            }
            if (!await confirmDiscard() || (trigger && !trigger.isConnected) || active !== notes || noteBusy) return;
            const original = mode === "edit" && item ? item.body : "";
            draft = {
                id: targetId,
                mode,
                team: item ? Boolean(item.team) : false,
                version: item ? item.edit_version : "",
                original,
                body: original,
                existingAttachments: mode === "edit" && item ? [...(item.attachments || [])] : [],
                removedIds: new Set(),
                files: [],
            };
            showDraft(item, trigger);
            draftBody.focus();
        }

        if (newNoteBtn) {
            newNoteBtn.addEventListener("click", () => beginDraft(null, "new", newNoteBtn));
        }
        if (draftTeamToggle) {
            draftTeamToggle.addEventListener("change", () => {
                if (draft?.mode === "new") draft.team = draftTeamToggle.checked;
            });
        }

        function restoreDraft(page) {
            if (!draft) return;
            if (draft.mode === "new") {
                showDraft(null, newNoteBtn);
                return;
            }
            const item = page.items.find(note => note.id === draft.id);
            const permitted = item && item.team === draft.team && (draft.mode === "reply"
                ? item.can_reply : item.own && item.can_change);
            if (!permitted) {
                cancelDraft();
                status.textContent = "Исходная заметка больше недоступна. Черновик не отправлен.";
                return;
            }
            if (draft.mode === "edit") {
                draft.existingAttachments = [...(item.attachments || [])];
            }
            const row = Array.from(list.children).find(entry => entry.dataset.noteId === item.id);
            showDraft(item, row?.querySelector(draft.mode === "reply" ? "[data-note-reply]" : "[data-note-edit]"));
            if (draft.mode === "edit" && item.edit_version !== draft.version) {
                status.textContent = "Заметка изменилась. Черновик сохранён, но записать его поверх новой версии нельзя.";
            }
        }

        async function mutateNote(url, method, data) {
            if (noteBusy) return;
            noteBusy = true;
            const token = ++generation;
            draftSubmit.disabled = draftCancel.disabled = draftBody.disabled = older.disabled = latest.disabled = true;
            if (newNoteBtn) newNoteBtn.disabled = true;
            if (draftFileInput) draftFileInput.disabled = true;
            try {
                const response = await fetch(url, { method, body: data, cache: "no-store" });
                if (response.status === 409) {
                    if (token === generation && active === notes) {
                        status.textContent = "Заметка уже изменилась. Откройте актуальную версию перед правкой.";
                    }
                    return;
                }
                if (response.status === 422) {
                    let msg = "Проверьте вложенные файлы (до 5 МБ в сумме).";
                    try {
                        const err = await response.json();
                        if (err?.detail) msg = err.detail;
                    } catch {}
                    if (token === generation && active === notes) {
                        if (draftError) {
                            draftError.textContent = msg;
                            draftError.hidden = false;
                        } else {
                            status.textContent = msg;
                        }
                    }
                    return;
                }
                if (!response.ok) throw new Error();
                const page = await response.json();
                if (method !== "DELETE") cancelDraft();
                if (active !== notes) return;
                if (token !== generation) {
                    loadHistory();
                    return;
                }
                renderHistory(page);
                if (draft) {
                    if (draft.mode === "new" || page.items.some(note => note.id === draft.id)) restoreDraft(page);
                    else loadHistory();
                }
                if (!page.focus) (list.firstElementChild || notes.querySelector("[data-task-context-close]")).focus();
            } catch {
                if (token === generation && active === notes) {
                    status.textContent = "Не удалось подтвердить изменение. Проверьте историю.";
                }
            } finally {
                noteBusy = false;
                draftSubmit.disabled = draftCancel.disabled = draftBody.disabled = older.disabled = latest.disabled = false;
                if (newNoteBtn) newNoteBtn.disabled = false;
                if (draftFileInput) draftFileInput.disabled = false;
            }
        }

        function noteMutationData() {
            const data = new FormData();
            data.set("_csrf", form.elements.namedItem("_csrf").value);
            return data;
        }

        draftBody.addEventListener("input", () => {
            if (draft?.ready && !editor.hidden) draft.body = draftBody.value;
        });
        draftCancel.addEventListener("click", async () => {
            if (await confirmDiscard()) cancelDraft(true);
        });
        editor.addEventListener("submit", event => {
            event.preventDefault();
            if (noteBusy || active !== notes || !draft?.ready || editor.hidden) return;
            const { id, mode, team, version, files, removedIds } = draft;
            const hasContent =
                Boolean(draftBody.value.trim())
                || files.length > 0
                || (mode === "edit" && draftExistingKept().length > 0);
            if (!hasContent) {
                if (draftError) {
                    draftError.textContent = "Введите текст заметки или прикрепите файл.";
                    draftError.hidden = false;
                }
                return;
            }
            const data = noteMutationData();
            data.set("body", draftBody.value);
            for (const file of files) data.append("files", file);
            if (mode === "reply") {
                data.set("reply_to_id", id);
                if (team) data.set("team", "on");
                mutateNote(form.action, "POST", data);
            } else if (mode === "new") {
                if (draftTeamToggle ? draftTeamToggle.checked : team) data.set("team", "on");
                mutateNote(form.action, "POST", data);
            } else {
                data.set("edit_version", version);
                for (const attId of removedIds) data.append("remove_attachment_id", attId);
                mutateNote(form.action + "/" + encodeURIComponent(id), "PATCH", data);
            }
        });

        async function removeSavedAttachment(item, att) {
            if (noteBusy || active !== notes) return;
            const remainingCount = (item.attachments || []).filter(entry => entry.id !== att.id).length;
            if (!item.body && remainingCount === 0) {
                confirmDelete(item);
                return;
            }
            const data = noteMutationData();
            data.set("body", item.body || "");
            data.set("edit_version", item.edit_version || "");
            data.append("remove_attachment_id", att.id);
            mutateNote(form.action + "/" + encodeURIComponent(item.id), "PATCH", data);
        }

        async function confirmDelete(item) {
            if (noteBusy || typeof globalThis.uiConfirm !== "function") return;
            const token = generation;
            const confirmed = await globalThis.uiConfirm({
                title: "Удалить заметку?",
                message: "Текст заметки и прикреплённые файлы будут удалены безвозвратно. Ответы останутся, но без цитаты и ссылки.",
                label: "Удалить",
            });
            if (!confirmed || active !== notes || token !== generation || noteBusy) return;
            if (draft?.id === item.id) cancelDraft();
            mutateNote(form.action + "/" + encodeURIComponent(item.id), "DELETE", noteMutationData());
        }

        function clearHistory() {
            generation++;
            if (draft) draft.ready = false;
            hideDraft();
            list.replaceChildren();
            older.hidden = latest.hidden = true;
            status.textContent = "";
            older.removeAttribute("data-before");
        }
        function renderHistory(page, previous = false) {
            parkEditor();
            const batch = document.createDocumentFragment();
            let target;
            for (const item of page.items) {
                const entry = template.content.firstElementChild.cloneNode(true);
                entry.dataset.own = item.own ? "true" : "false";
                entry.dataset.noteId = item.id;
                const authorEl = entry.querySelector("strong");
                if (item.own) {
                    authorEl.textContent = item.team ? "Я · Для команды" : "Я · личная заметка";
                } else {
                    authorEl.textContent = item.author_username || "Участник";
                    authorEl.classList.add("task-note-author-peer");
                }
                const link = entry.querySelector("a");
                link.textContent = item.created_at;
                link.href = "?tab=manage&note=" + encodeURIComponent(item.id);
                link.addEventListener("click", async event => {
                    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey
                        || event.altKey || event.shiftKey || (link.target && link.target !== "_self")
                        || !isDirty()) return;
                    event.preventDefault();
                    const destination = link.href;
                    if (await confirmDiscard() && link.isConnected) location.assign(destination);
                });
                const bodyEl = entry.querySelector(".task-note-body");
                bodyEl.textContent = item.body || "";
                bodyEl.hidden = !item.body;

                const attList = entry.querySelector("[data-note-attachments]");
                const attachments = item.attachments || [];
                if (attList && attachments.length > 0) {
                    attList.hidden = false;
                    for (const att of attachments) {
                        const img = isImageMeta(att.content_type, att.filename);
                        const thumbUrl = img && att.url ? `${att.url}${att.url.includes("?") ? "&" : "?"}inline=1` : null;
                        attList.append(createFileTile({
                            filename: att.filename,
                            sizeBytes: att.size_bytes,
                            isImage: img,
                            thumbUrl,
                            downloadUrl: att.url,
                            onRemove: item.can_change ? () => removeSavedAttachment(item, att) : null,
                            removeLabel: `Удалить файл ${att.filename}`,
                        }));
                    }
                }

                const showReply = Boolean(item.can_reply) && !(item.own && !item.team);
                entry.querySelector("[data-note-edited]").hidden = !item.edited;
                entry.querySelector(".task-note-actions").hidden = !(item.edited || showReply || item.can_change);
                const quote = entry.querySelector("[data-note-quote]");
                if (item.reply) {
                    quote.hidden = false;
                    quote.textContent = item.reply.excerpt;
                    quote.setAttribute("aria-label", "К исходной заметке: " + item.reply.excerpt);
                    quote.addEventListener("click", async () => {
                        if (noteBusy || !await confirmDiscard() || active !== notes || !quote.isConnected) return;
                        cancelDraft();
                        loadHistory({ note: item.reply.id });
                    });
                }
                const reply = entry.querySelector("[data-note-reply]");
                reply.hidden = !showReply;
                reply.addEventListener("click", () => beginDraft(item, "reply", reply));
                const edit = entry.querySelector("[data-note-edit]");
                edit.hidden = !item.can_change;
                edit.addEventListener("click", () => beginDraft(item, "edit", edit));
                const remove = entry.querySelector("[data-note-delete]");
                remove.hidden = !item.can_change;
                remove.addEventListener("click", () => confirmDelete(item));
                if (item.id === page.focus) target = entry;
                batch.append(entry);
            }
            if (page.focus && !target) throw new Error("Missing note");
            if (previous) list.prepend(batch);
            else list.replaceChildren(batch);
            if (opener) {
                if (list.childElementCount > 0) opener.hidden = false;
                else if (!previous) opener.hidden = true;
            }
            status.textContent = list.childElementCount ? "" : "Здесь появятся ваши заметки.";
            older.hidden = !page.older;
            older.dataset.before = page.older || "";
            if (target) {
                target.focus({ preventScroll: true });
                target.scrollIntoView({ block: "center" });
            } else if (!previous) {
                scrollPanelToTop(notes);
            }
        }
        async function loadHistory(params = {}) {
            const previous = Boolean(params.before);
            const resume = !previous && draft && draft.id && !params.note;
            if (resume) params = { note: draft.id };
            if (!previous) clearHistory();
            const token = ++generation;
            status.textContent = "Загружаем заметки…";
            older.disabled = true;
            let responseStatus;
            try {
                const response = await fetch(form.action + "?" + new URLSearchParams(params), { cache: "no-store" });
                responseStatus = response.status;
                if (!response.ok) throw new Error();
                const page = await response.json();
                if (token !== generation || active !== notes) return;
                renderHistory(page, previous);
                if (resume || (draft && draft.mode === "new")) restoreDraft(page);
                if (params.note) latest.hidden = false;
            } catch {
                if (token !== generation) return;
                clearHistory();
                if (resume && [401, 403, 404].includes(responseStatus)) cancelDraft();
                status.textContent = resume
                    ? "Не удалось подтвердить доступ к исходной заметке. Черновик не отправлен."
                    : "Не удалось открыть заметки.";
                latest.hidden = false;
            } finally {
                older.disabled = false;
            }
        }
        older.addEventListener("click", () => loadHistory({ before: older.dataset.before }));
        latest.addEventListener("click", async () => {
            if (noteBusy || (draft?.ready && !await confirmDiscard())) return;
            if (draft?.ready) cancelDraft();
            loadHistory();
        });

        form.addEventListener("submit", async event => {
            event.preventDefault();
            if (submit.disabled || noteBusy) return;
            if (draft) {
                error.textContent = "Сначала завершите или отмените черновик в заметках.";
                error.hidden = false;
                return;
            }
            const data = new FormData(form);
            if (!String(data.get("body") || "").trim() && formFiles.length === 0) {
                error.textContent = "Введите текст заметки.";
                error.hidden = false;
                return;
            }
            for (const file of formFiles) data.append("files", file);
            error.hidden = true;
            const controls = form.querySelectorAll("button, textarea, input[type=checkbox], input[type=file]");
            controls.forEach(control => control.disabled = true);
            try {
                const response = await fetch(form.action, { method: "POST", body: data });
                if (response.status === 422) {
                    let msg = "Проверьте вложенные файлы (до 5 МБ в сумме).";
                    try {
                        const err = await response.json();
                        if (err?.detail) msg = err.detail;
                    } catch {}
                    error.textContent = msg;
                    error.hidden = false;
                    return;
                }
                if (!response.ok) throw new Error();
                const page = await response.json();
                if (!page.focus || !page.items.some(item => item.id === page.focus && item.own)) throw new Error();
                if (tab !== "manage") grid.querySelector('[data-hub-tab-btn="manage"]').click();
                clearHistory();
                returnFocus = opener;
                showPanel(notes);
                renderHistory(page);
                form.reset();
                formFiles = [];
                renderFormFiles();
            } catch {
                clearHistory();
                if (active === notes) showPanel(null);
                error.textContent = "Не удалось подтвердить сохранение. Проверьте историю перед повторной попыткой.";
                error.hidden = false;
            } finally {
                controls.forEach(control => control.disabled = false);
            }
        });
        const deepLink = new URLSearchParams(location.search).get("note");
        if (deepLink && tab === "manage") {
            returnFocus = opener;
            showPanel(notes);
            loadHistory({ note: deepLink });
        }
    }

    const nestedDialog = () => document.querySelector("dialog:modal:not(.task-instructions-layer)");
    function resizePanel() {
        if (nestedDialog()) return;
        if (!active) return;
        const focused = document.activeElement;
        syncLayer(active);
        if (active.contains(focused)) focused.focus({ preventScroll: true });
    }
    wide.addEventListener("change", resizePanel);
    document.addEventListener("close", event => {
        if (event.target.matches("dialog:not(.task-instructions-layer)")) resizePanel();
    }, true);
    document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented || !active || nestedDialog()) return;
        event.preventDefault();

        showPanel(null);
    });
    if (embedded) {
        window.addEventListener("message", event => {
            if (event.origin !== location.origin || event.source !== window.parent) return;
            if (event.data?.type !== "task-editor-hide-instructions") return;
            const child = nestedDialog();
            if (child) child.requestClose?.();
            else showPanel(null);
        });
    }

    if (!sidebar) return;
    sidebar.addEventListener("keydown", event => {
        // Allow the shared model picker to dismiss itself before the task panel.
        if (event.key === "Escape" && event.target.closest("[data-chat-model-picker][open]")) {
            event.preventDefault();
        }
    });
    const history = sidebar.querySelector("[data-revision-switcher]");
    if (history) {
        const comparison = grid.querySelector("[data-revision-dialog]");
        history.querySelectorAll("[data-revision-compare]").forEach(button => {
            button.addEventListener("click", () => {
                const template = button.parentElement.querySelector("[data-revision-content]");
                comparison.querySelector("#task-diff-title").textContent = button.dataset.comparisonTitle;
                comparison.querySelector("[data-diff-content]").replaceChildren(template.content.cloneNode(true));
                comparison.showModal();
            });
        });
        history.querySelectorAll("[data-rollback-btn]").forEach(button => {
            button.addEventListener("click", () => {
                // The confirmation owns focus; leave the trigger available on cancel.
                document.querySelector("#ui-confirm")?.addEventListener("close", () => {
                    history.open = false;
                    history.querySelector("summary").focus();
                }, { once: true });
            });
        });

        // A personal list preference only. Never remove append-only run evidence.
        const hideForms = [...history.querySelectorAll("[data-hide-version]")];
        const reveal = history.querySelector("[data-revision-reveal]");
        const pref = "task_hidden_versions:" + history.dataset.historyScope;
        const hidden = new Set();
        try {
            const saved = JSON.parse(localStorage.getItem(pref) || "[]");
            if (Array.isArray(saved)) saved.forEach(id => hidden.add(id));
        } catch (_) { /* Allow session-only hiding when storage is disabled. */ }
        function syncHistory(save) {
            let count = 0;
            for (const form of hideForms) {
                const item = form.closest("[data-revision-item]");
                item.hidden = hidden.has(item.dataset.revisionItem);
                if (item.hidden) count++;
            }
            reveal.hidden = !count;
            reveal.textContent = "Вернуть скрытые версии (" + count + ")";
            if (!save) return;
            try {
                localStorage.setItem(pref, JSON.stringify([...hidden].slice(-50)));
            } catch (_) { /* Session only. */ }
            history.querySelector("summary").focus();
        }
        for (const form of hideForms) {
            form.addEventListener("submit", event => {
                event.preventDefault();
                hidden.add(form.closest("[data-revision-item]").dataset.revisionItem);
                syncHistory(true);
            });
        }
        reveal.addEventListener("click", () => {
            hidden.clear();
            syncHistory(true);
        });
        syncHistory(false);
    }
    const picker = sidebar.querySelector("[data-instruction-picker]");
    const selection = picker?.querySelector("[data-popover-value]");
    const status = picker?.querySelector("[data-template-status]");
    const empty = sidebar.querySelector("[data-instruction-empty]");
    const override = sidebar.querySelector("[data-task-override-badge]");
    const original = sidebar.querySelector("[data-methodology-form]")?.cloneNode(true);
    let pending;
    let listeners = new AbortController();
    function mount(form, preview = false) {
        listeners?.abort();
        listeners = new AbortController();
        sidebar.querySelector("[data-methodology-form]")?.remove();
        if (empty) empty.hidden = preview;
        if (override) override.hidden = preview;
        if (form) {
            sidebar.append(form);
            bindForm(form, preview, listeners.signal);
        }
    }
    function restore() {
        pending?.abort();
        if (selection) {
            selection.value = "saved";
            for (const option of picker.querySelectorAll("[data-popover-option]")) {
                const saved = option.dataset.popoverOption === "saved";
                option.setAttribute("aria-selected", String(saved));
                if (saved) picker.querySelector("[data-popover-label]").textContent =
                    option.querySelector("[data-popover-option-label]").textContent;
            }
            status.textContent = "";
        }
        mount(original?.cloneNode(true));
    }
    sidebar.addEventListener("instruction:discard", restore);
    selection?.addEventListener("change", async () => {
        pending?.abort();
        if (selection.value === "saved") {
            restore();
            return;
        }
        const controller = pending = new AbortController();
        const url = new URL(picker.dataset.previewUrl, location.origin);
        if (selection.value !== "off") url.searchParams.set("scenario_id", selection.value);
        mount(null, true);
        status.textContent = "Загрузка шаблона…";
        try {
            const response = await fetch(url, {signal: controller.signal, cache: "no-store"});
            if (!response.ok) throw new Error();
            const doc = new DOMParser().parseFromString(await response.text(), "text/html");
            if (controller.signal.aborted) return;
            const form = doc.querySelector("[data-methodology-form]");
            if (!form || form.elements.expected_version.value !== picker.dataset.version ||
                form.elements.template_scenario_id.value !== (selection.value === "off" ? "" : selection.value)) {
                throw new Error();
            }
            mount(document.importNode(form, true), true);
            status.textContent = "Черновик · после сохранения появится версия v" +
                (Number(form.dataset.methodologyRevision) + 1) +
                (selection.value === "off" ? ". Анализ будет отключён." :
                    ". Анализ может расходовать баланс при запуске, в том числе по расписанию.");
        } catch {
            if (controller.signal.aborted) return;
            status.textContent = "Не удалось загрузить шаблон. Выберите другой или обновите страницу.";
        }
    });
    bindForm(sidebar.querySelector("[data-methodology-form]"), false, listeners.signal);

    function bindForm(form, preview, signal) {
        if (!form) return;
        // 3-stop thinking effort slider
        const effortValues = ["low", "medium", "high"];
        const effortLabels = { low: "Быстрый", medium: "Сбалансированный", high: "Глубокий" };
        const effortSlider = form.querySelector("[data-effort-slider]");
        const effortInput = form.querySelector("[data-effort-input]");
        const effortBadge = form.querySelector("[data-effort-badge]");

        function applyEffortIndex(idx) {
            const clamped = Math.max(0, Math.min(2, Number(idx) || 0));
            const val = effortValues[clamped];
            if (effortSlider) effortSlider.value = String(clamped);
            if (effortInput) effortInput.value = val;
            form.dispatchEvent(new CustomEvent("model-picker:effort", { bubbles: true, detail: val }));
            if (effortBadge) {
                effortBadge.textContent = effortLabels[val] || val;
                effortBadge.dataset.tone = val;
            }
        }

        if (effortSlider) {
            effortSlider.addEventListener("input", () => applyEffortIndex(effortSlider.value));
            form.querySelectorAll("[data-effort-stop]").forEach((btn) => {
                btn.addEventListener("click", () => applyEffortIndex(btn.dataset.effortStop));
            });
        }

        // 3-stop toxicity slider
        const toxLabels = { low: "Чувствительный", medium: "Сбалансированный", high: "Только критичная" };
        const toxSlider = form.querySelector("[data-tox-slider]");
        const toxInput = form.querySelector("[data-tox-input]");
        const toxBadge = form.querySelector("[data-tox-badge]");

        if (toxSlider) {
            toxSlider.addEventListener("input", () => {
                const clamped = Math.max(0, Math.min(2, Number(toxSlider.value) || 0));
                const val = effortValues[clamped];
                if (toxInput) toxInput.value = val;
                if (toxBadge) {
                    toxBadge.textContent = toxLabels[val] || val;
                    toxBadge.dataset.tone = val;
                }
            });
        }

        // Ownership radio cards: task_override vs update_scenario
        const otherTasksBox = form.querySelector("[data-other-tasks-sync]");
        const modeRadios = form.querySelectorAll("[data-save-mode-radio]");
        function syncOwnershipCards() {
            let selectedMode = "task_override";
            modeRadios.forEach((radio) => {
                const card = radio.closest("[data-save-mode-card]");
                if (card) card.classList.toggle("is-selected", radio.checked);
                if (radio.checked) selectedMode = radio.value;
            });
            if (otherTasksBox) {
                otherTasksBox.hidden = selectedMode !== "update_scenario";
            }
        }
        modeRadios.forEach((radio) => {
            radio.addEventListener("change", syncOwnershipCards);
        });
        syncOwnershipCards();

        const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
        const scopeClosers = [];
        const parseTokens = raw => String(raw || "").split(",").map(part => part.trim()).filter(Boolean);
        for (const block of form.querySelectorAll("[data-scope-block]")) {
            const row = form.querySelector(`[data-analysis-pill="${block.dataset.scopeBlock}"]`);
            const toggle = row?.querySelector("[data-methodology-nested-toggle]");
            const check = row?.querySelector("[data-analysis-checkbox]");
            if (!toggle || !check) continue;
            row.append(block);
            const childOptions = [...block.querySelectorAll("[data-scope-option]")];
            const slider = block.querySelector("[data-tox-slider]");
            const textInput = block.querySelector("[data-methodology-compact-text]");
            const tokensList = block.querySelector("[data-scope-tokens]");
            // Start nested selectors collapsed, revealing only selected child values until expanded.
            let open = false;
            const renderTokens = () => {
                if (!tokensList || !textInput) return 0;
                const tokens = parseTokens(textInput.value);
                tokensList.replaceChildren(...tokens.map(word => {
                    const chip = document.createElement("span");
                    chip.className = "task-methodology-token-chip";
                    chip.textContent = word;
                    return chip;
                }));
                return tokens.length;
            };
            const sync = () => {
                const expanded = check.checked && open;
                if (textInput && tokensList) {
                    const count = renderTokens();
                    if (!expanded && textInput.contains(document.activeElement)) {
                        (check.checked ? toggle : check).focus({preventScroll: true});
                    }
                    textInput.hidden = !expanded;
                    tokensList.hidden = !check.checked || expanded || count === 0;
                    block.hidden = !check.checked || (!expanded && count === 0);
                } else if (childOptions.length) {
                    let visibleCount = 0;
                    for (const opt of childOptions) {
                        const selected = Boolean(opt.querySelector('input[type="checkbox"]')?.checked);
                        const hideOpt = !check.checked || (!expanded && !selected);
                        if (hideOpt && opt.contains(document.activeElement)) {
                            (check.checked ? toggle : check).focus({preventScroll: true});
                        }
                        opt.hidden = hideOpt;
                        if (!hideOpt) visibleCount++;
                    }
                    block.hidden = !check.checked || (!expanded && visibleCount === 0);
                } else if (slider) {
                    if (!expanded && slider.contains(document.activeElement)) {
                        (check.checked ? toggle : check).focus({preventScroll: true});
                    }
                    slider.hidden = !expanded;
                    block.hidden = !check.checked;
                } else {
                    if (!expanded && block.contains(document.activeElement)) {
                        (check.checked ? toggle : check).focus({preventScroll: true});
                    }
                    block.hidden = !expanded;
                }
                toggle.hidden = !check.checked;
                toggle.setAttribute("aria-expanded", String(expanded));
            };
            scopeClosers.push(() => {
                if (open) {
                    open = false;
                    sync();
                }
            });
            toggle.addEventListener("click", () => {
                open = !open;
                sync();
                if (open && textInput && !textInput.hidden) textInput.focus({preventScroll: true});
            });
            if (childOptions.length) {
                block.addEventListener("change", () => sync());
            }
            if (textInput) {
                textInput.addEventListener("input", () => renderTokens());
                textInput.addEventListener("keydown", event => {
                    if (event.key !== "Escape" || event.isComposing || !open || !check.checked) return;
                    event.preventDefault();
                    open = false;
                    sync();
                });
            }
            check.addEventListener("change", () => {
                open = check.checked;
                sync();
            });
            sync();
        }

        for (const button of form.querySelectorAll("[data-methodology-choice-toggle]")) {
            const choices = document.getElementById(button.getAttribute("aria-controls"));
            const options = [...choices.querySelectorAll(":scope > [data-methodology-choice]")];
            if (!options.length) continue;
            const optionSelection = option => option.querySelector("[data-analysis-checkbox], [name=focus_options]");
            const isCompactVisible = option => {
                const check = optionSelection(option);
                if (!check?.checked) return false;
                const individual = option.querySelector("[data-methodology-compact-text]");
                return !individual || parseTokens(individual.value).length > 0;
            };
            let animations = [];
            let expanded = false;
            const frames = [{opacity: 0, transform: "translateY(-4px)"}, {opacity: 1, transform: "none"}];
            const sync = (preserveFocus = false) => {
                for (const option of options) {
                    const hasFocus = option.contains(document.activeElement);
                    const hidden = !expanded && !isCompactVisible(option) && !(preserveFocus && hasFocus);
                    if (hidden && hasFocus) button.focus({preventScroll: true});
                    option.hidden = hidden;
                }
            };
            const setExpanded = (open, animate = false) => {
                for (const item of animations) item.cancel();
                for (const option of options) option.inert = false;
                animations = [];
                expanded = open;
                if (!open && choices.id === "tm-analysis-choices") {
                    for (const collapseNested of scopeClosers) collapseNested();
                }
                button.setAttribute("aria-expanded", String(open));
                const action = open ? "Скрыть" : "Показать все";
                button.setAttribute("aria-label", `${action}: ${choices.getAttribute("aria-label").toLowerCase()}`);
                const text = button.querySelector("[data-methodology-choice-toggle-text]");
                if (text) text.textContent = action;
                const others = options.filter(option => !isCompactVisible(option));
                if (!open && others.some(option => option.contains(document.activeElement))) button.focus();
                if (!animate || motion.matches || !others.length || !others[0].animate) {
                    sync();
                    return;
                }
                if (open) sync();
                const running = others.map(option => {
                    option.hidden = false;
                    if (!open) option.inert = true;
                    return option.animate(open ? frames : [...frames].reverse(),
                        {duration: 180, easing: "ease-out", fill: "forwards"});
                });
                animations = running;
                Promise.allSettled(running.map(item => item.finished)).then(() => {
                    if (animations !== running) return;
                    sync();
                    for (const item of running) item.cancel();
                    for (const option of others) option.inert = false;
                    animations = [];
                });
            };
            const refresh = event => {
                if (animations.length) return;
                sync(event.target.matches("[data-methodology-compact-text]"));
            };
            choices.addEventListener("change", refresh);
            choices.addEventListener("input", refresh);
            choices.addEventListener("focusout", () => queueMicrotask(() => {
                if (!animations.length) sync(true);
            }));
            button.hidden = false;
            setExpanded(false);
            button.addEventListener("click", () => setExpanded(!expanded, true));
            motion.addEventListener("change", () => setExpanded(expanded), {signal});
        }

        const ignored = new Set(["_csrf", "_methodology_attempt", "expected_version", "embedded", "save_mode", "sync_task_ids"]);
        const snapshot = () => JSON.stringify([...new FormData(form)]
            .filter(([name]) => !ignored.has(name))
            .map(([name, value]) => [name, String(value).trim()]));
        const baseline = snapshot();
        const syncDirty = () => {
            const dirty = preview || snapshot() !== baseline;
            for (const region of form.querySelectorAll("[data-methodology-dirty-only]")) region.hidden = !dirty;
            return dirty;
        };
        form.addEventListener("input", syncDirty);
        form.addEventListener("change", syncDirty);
        form.addEventListener("click", () => queueMicrotask(syncDirty));
        window.addEventListener("pageshow", syncDirty, {signal});
        const scope = history?.dataset.historyScope;
        const attemptVersions = [form.elements.namedItem("expected_version")?.value,
            form.dataset.methodologyRevision, form.dataset.methodologyScenarioStamp];
        const attemptBase = attemptVersions.every(Boolean) ? JSON.stringify(attemptVersions) : null;
        const attemptKey = scope ? `task:methodology-attempt:${scope}` : null;
        const failure = new URLSearchParams(location.search).get("methodology_failed");
        const editable = () => [...form.elements].filter(field => field.name && !field.disabled &&
            !["save_mode", "sync_task_ids"].includes(field.name) &&
            (field.type !== "hidden" || field === effortInput || field === toxInput || field.name === "llm_model_id"));
        try {
            const saved = attemptKey && JSON.parse(sessionStorage.getItem(attemptKey) || "null");
            if (attemptKey) sessionStorage.removeItem(attemptKey);
            // A validation retry may reuse a draft only against its original task,
            // pinned plan and live template. Conflicts are deliberately not replayed.
            if (saved && failure && attemptBase && saved.base === attemptBase &&
                saved.attempt === failure && Date.now() - saved.at < 30000) {
                for (const field of editable()) {
                    const values = saved.fields[field.name];
                    if (!Array.isArray(values)) continue;
                    if (field.name === "llm_model_id") {
                        const picker = field.closest("[data-chat-model-picker]");
                        const option = [...(picker?.querySelectorAll("[data-chat-model-option]") || [])]
                            .find(button => button.dataset.id === values[0] && !button.disabled);
                        option?.click();
                        continue;
                    }
                    if (field.type === "checkbox" || field.type === "radio") field.checked = values.includes(field.value);
                    else if (values.length === 1) field.value = values[0];
                    field.dispatchEvent(new Event("change", {bubbles: true}));
                }
                if (effortInput) applyEffortIndex(effortValues.indexOf(effortInput.value));
                if (toxInput && toxSlider) {
                    toxSlider.value = String(Math.max(0, effortValues.indexOf(toxInput.value)));
                    toxSlider.dispatchEvent(new Event("input", {bubbles: true}));
                }
            }
        } catch (_) { /* Native form submission works without storage. */ }
        form.addEventListener("submit", (event) => {
            if (!syncDirty()) {
                event.preventDefault();
                return;
            }
            if (preview) {
                if (snapshot() !== baseline) {
                    const marker = document.createElement("input");
                    marker.type = "hidden";
                    marker.name = "template_edited";
                    marker.value = "1";
                    form.appendChild(marker);
                }
                return;
            }
            if (!attemptKey || !attemptBase || !window.crypto?.randomUUID) return;
            const data = new FormData(form);
            const fields = Object.fromEntries(editable().map(field => [field.name, data.getAll(field.name)]));
            try {
                const attempt = window.crypto.randomUUID();
                sessionStorage.setItem(attemptKey, JSON.stringify({at: Date.now(), attempt, base: attemptBase, fields}));
                let marker = form.querySelector('[name="_methodology_attempt"]');
                if (!marker) {
                    marker = document.createElement("input");
                    marker.type = "hidden";
                    marker.name = "_methodology_attempt";
                    form.appendChild(marker);
                }
                marker.value = attempt;
            } catch (_) { /* Do not block submission. */ }
        });
        syncDirty();
    }
})();
