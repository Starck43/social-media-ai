/**
 * Shared Evidence Drawer (context-panel) & Chat Context Handoff (P12-T06 / P20-T21)
 *
 * Implements the cross-domain evidence drawer contract and global Ask Agent dock:
 * - Evidence panel: listens for [data-evidence-trigger] / [data-evidence-ref] / [data-evidence-anchor]
 * - Chat dock: detects page/object context + contextual question suggestions, sends inline via AJAX POST /web/chat
 *   with local_only/company boundary enforcement and graceful non-AJAX fallback.
 */
(function() {
    function initContextPanel() {
        const panel = document.getElementById('context-panel');
        if (!panel) return;

        document.addEventListener('click', function(event) {
            const trigger = event.target.closest('[data-evidence-trigger], [data-evidence-ref], [data-evidence-anchor]');
            if (!trigger || panel.contains(trigger)) return;

            // Do not override explicit close buttons
            if (event.target.closest('[data-dialog-close]')) return;

            const title = trigger.getAttribute('data-evidence-title') || trigger.innerText.trim() || 'Доказательство';
            const ref = trigger.getAttribute('data-evidence-ref') || trigger.getAttribute('data-evidence-anchor') || '';
            const hash = trigger.getAttribute('data-evidence-hash') || '';
            const anchor = trigger.getAttribute('data-evidence-anchor') || ref;
            const boundary = trigger.getAttribute('data-evidence-boundary') || 'cloud';
            const contextType = trigger.getAttribute('data-evidence-context-type') || trigger.getAttribute('data-context-type') || 'object';
            const contextId = trigger.getAttribute('data-evidence-context-id') || trigger.getAttribute('data-context-id') || ref || '';

            const titleEl = panel.querySelector('[data-evidence-title]');
            if (titleEl) titleEl.textContent = title;

            const refEl = panel.querySelector('[data-evidence-ref]');
            if (refEl) refEl.textContent = ref;

            const hashEl = panel.querySelector('[data-evidence-hash]');
            if (hashEl) hashEl.textContent = hash;

            const anchorEl = panel.querySelector('[data-evidence-anchor]');
            if (anchorEl) anchorEl.textContent = anchor;

            const boundaryEl = panel.querySelector('[data-evidence-boundary]');
            if (boundaryEl) {
                boundaryEl.textContent = boundary;
                if (boundary === 'local_only') {
                    boundaryEl.classList.add('text-amber-600', 'font-bold');
                } else {
                    boundaryEl.classList.remove('text-amber-600', 'font-bold');
                }
            }

            const chatLink = panel.querySelector('[data-chat-handoff]');
            if (chatLink) {
                const url = new URL('/web/chat', window.location.origin);
                if (contextType) url.searchParams.set('context_type', contextType);
                if (contextId) url.searchParams.set('context_id', contextId);
                if (boundary) url.searchParams.set('boundary', boundary);
                chatLink.href = url.pathname + url.search;
                chatLink.hidden = false;
            }

            if (typeof panel.showModal === 'function' && !panel.open) {
                panel.showModal();
            } else if (!panel.open) {
                panel.setAttribute('open', '');
            }
        });
    }

    function safeJsonParse(raw, fallback) {
        if (!raw || typeof raw !== 'string') return fallback;
        try {
            return JSON.parse(raw);
        } catch (_) {
            return fallback;
        }
    }

    function renderContextQuestions(container, suggestions, { disabled = false, onSelect } = {}) {
        container.replaceChildren();
        const items = Array.isArray(suggestions)
            ? suggestions.filter(item => item && typeof item.label === 'string' && typeof item.prompt === 'string')
            : [];
        for (const item of items) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'chat-dock-suggestion-btn';
            btn.textContent = item.label;
            btn.title = item.prompt;
            btn.disabled = disabled;
            btn.setAttribute('data-dock-suggestion', '');
            btn.setAttribute('data-prompt', item.prompt);
            if (onSelect) btn.addEventListener('click', () => onSelect(item.prompt));
            container.append(btn);
        }
        return items.length;
    }

    document.addEventListener('task-chat:questions-mount', event => {
        const { suggestions, onSelect } = event.detail;
        renderContextQuestions(event.target, suggestions, { onSelect });
    });

    function initChatDock() {
        const dock = document.getElementById('chat-dock-drawer');
        const toggleBtn = document.getElementById('chat-dock-toggle');
        if (!dock || !toggleBtn) return;

        let activeLauncher = toggleBtn;
        let dockPending = false;
        const todayDock = dock.getAttribute('data-dock-default-section') === 'dashboard';
        const dockTitleEl = document.getElementById('chat-dock-title');
        const defaultDockHeading = dockTitleEl?.textContent?.trim() || 'Спросить агента';
        const chipEl = dock.querySelector('[data-dock-context-chip]');
        const chipTypeEl = dock.querySelector('[data-dock-chip-type]');
        const chipTitleEl = dock.querySelector('[data-dock-chip-title]');
        const chipSummaryEl = dock.querySelector('[data-dock-chip-summary]');
        const removeChipBtn = dock.querySelector('[data-dock-remove-chip]');
        const boundaryBadge = dock.querySelector('[data-dock-boundary-badge]');
        const refusalAlert = dock.querySelector('[data-dock-local-only-refusal]');
        const suggestionsWrap = dock.querySelector('[data-dock-suggestions-wrap]');
        const suggestionsEl = dock.querySelector('[data-dock-suggestions]');
        const messagesEl = dock.querySelector('[data-dock-messages]');
        const sendBtn = dock.querySelector('[data-dock-send]');
        const openFullLink = dock.querySelector('[data-dock-open-full]');
        const inputEl = dock.querySelector('[data-dock-input]');
        const formEl = dock.querySelector('[data-dock-form]');
        const typeInput = dock.querySelector('[data-dock-input-type]');
        const idInput = dock.querySelector('[data-dock-input-id]');
        const pageContextInput = dock.querySelector('[data-dock-input-page-context]');
        const boundaryInput = dock.querySelector('[data-dock-input-boundary]');
        const conversationInput = dock.querySelector('[data-dock-input-conversation]');
        const draftInput = dock.querySelector('[data-dock-input-draft]');
        const strictGroundedInput = dock.querySelector('[data-dock-strict-grounded]');
        const inspectorEl = dock.querySelector('[data-dock-source-inspector]');
        const inspectorIndexEl = dock.querySelector('[data-dock-inspector-index]');
        const inspectorTypeEl = dock.querySelector('[data-dock-inspector-type]');
        const inspectorBoundaryEl = dock.querySelector('[data-dock-inspector-boundary]');
        const inspectorTitleEl = dock.querySelector('[data-dock-inspector-title]');
        const inspectorMetaEl = dock.querySelector('[data-dock-inspector-meta]');
        const inspectorExcerptEl = dock.querySelector('[data-dock-inspector-excerpt]');
        const inspectorOpenLink = dock.querySelector('[data-dock-inspector-open]');
        const inspectorAskBtn = dock.querySelector('[data-dock-inspector-ask]');
        const inspectorCloseBtn = dock.querySelector('[data-dock-inspector-close]');
        const bubbleSourceRefs = new WeakMap();
        let activeInspectedRef = null;

        function safeCitationUrl(url) {
            if (typeof url !== 'string') return '';
            const raw = url.trim();
            if (!raw || raw.length > 2048 || /[\s\\\x00-\x1f\x7f]/.test(raw)) return '';
            if (raw.startsWith('/web/') && !raw.startsWith('//')) return raw;
            if (/^https?:\/\//i.test(raw)) return raw;
            return '';
        }

        function sourceBoundaryLabel(boundary) {
            if (boundary === 'local_only') return 'Локальный контур';
            if (boundary === 'company') return 'Корпоративный контур';
            return 'Облачный контур';
        }

        function closeDockInspector() {
            activeInspectedRef = null;
            dock.classList.remove('is-inspector-open');
            if (inspectorEl) inspectorEl.hidden = true;
            if (messagesEl && typeof messagesEl.querySelectorAll === 'function') {
                messagesEl.querySelectorAll('[data-dock-citation-index]').forEach(btn => {
                    btn.setAttribute('aria-pressed', 'false');
                });
            }
        }

        function openDockInspector(ref, sourceBtn) {
            if (!ref || typeof ref !== 'object' || !inspectorEl) return;
            activeInspectedRef = ref;
            if (messagesEl && typeof messagesEl.querySelectorAll === 'function') {
                messagesEl.querySelectorAll('[data-dock-citation-index]').forEach(btn => {
                    btn.setAttribute('aria-pressed', btn === sourceBtn ? 'true' : 'false');
                });
            }
            if (inspectorIndexEl) inspectorIndexEl.textContent = '[' + ref.index + ']';
            if (inspectorTypeEl) inspectorTypeEl.textContent = ref.source_type || 'Источник';
            if (inspectorBoundaryEl) {
                const boundary = ref.boundary || 'cloud';
                inspectorBoundaryEl.textContent = sourceBoundaryLabel(boundary);
                inspectorBoundaryEl.setAttribute('data-boundary', boundary);
            }
            if (inspectorTitleEl) inspectorTitleEl.textContent = ref.title || ('Источник #' + ref.index);
            if (inspectorMetaEl) {
                const metaParts = [ref.author, ref.timestamp].filter(Boolean);
                inspectorMetaEl.textContent = metaParts.join(' · ');
                inspectorMetaEl.hidden = !metaParts.length;
            }
            if (inspectorExcerptEl) {
                inspectorExcerptEl.textContent = ref.excerpt || '';
                inspectorExcerptEl.hidden = !ref.excerpt;
            }
            if (inspectorOpenLink) {
                const safeHref = !ref.revoked ? safeCitationUrl(ref.open_url) : '';
                if (safeHref) {
                    inspectorOpenLink.setAttribute('href', safeHref);
                    inspectorOpenLink.hidden = false;
                } else {
                    inspectorOpenLink.setAttribute('href', '#');
                    inspectorOpenLink.hidden = true;
                }
            }
            if (inspectorAskBtn) {
                inspectorAskBtn.hidden = Boolean(ref.revoked);
            }
            inspectorEl.hidden = false;
            dock.classList.add('is-inspector-open');
        }

        function readLiveDraftProvider() {
            if (typeof window === 'undefined' || typeof window.__chatDockDraftContextProvider !== 'function') {
                return null;
            }
            try {
                const provided = window.__chatDockDraftContextProvider();
                return provided && typeof provided === 'object' ? provided : null;
            } catch (_) {
                return null;
            }
        }

        function readSectionDefaults() {
            const script = dock.querySelector('[data-dock-section-defaults]');
            const defaultsMap = safeJsonParse(script?.textContent, {});
            const section = dock.getAttribute('data-dock-default-section') || '';
            const list = defaultsMap && Array.isArray(defaultsMap[section]) ? defaultsMap[section] : [];
            return list;
        }

        function readPageDockData() {
            const script = typeof document.querySelector === 'function'
                ? document.querySelector('[data-dock-context-data]')
                : null;
            if (!script) return null;
            const parsed = safeJsonParse(script.textContent, null);
            return parsed && typeof parsed === 'object' ? parsed : null;
        }

        // A task page must not answer in the global conversation: the dock is
        // opened from that task's card, so its turn belongs to that task's
        // conversation. The server still authorizes the id; here it is a
        // selector only.
        function taskConversationValue(pageData) {
            const fromPage = pageData && typeof pageData.conversation === 'string' ? pageData.conversation : '';
            if (/^task:\d+$/.test(fromPage)) return fromPage;
            const rawId = pageData && typeof pageData.context_id === 'string' ? pageData.context_id : '';
            const match = /^task:(\d+)$/.exec(rawId);
            return match ? 'task:' + match[1] : '';
        }

        function renderSuggestions(suggestions, blocked) {
            if (!suggestionsWrap || !suggestionsEl) return;
            suggestionsWrap.hidden = !renderContextQuestions(suggestionsEl, suggestions, {
                disabled: Boolean(blocked || dockPending),
            });
        }

        function setSuggestionsDisabled(disabled) {
            if (!suggestionsEl || typeof suggestionsEl.querySelectorAll !== 'function') return;
            suggestionsEl.querySelectorAll('[data-dock-suggestion]').forEach(btn => {
                btn.disabled = Boolean(disabled);
            });
        }

        function appendDockBubble(role, text, options, meta = {}) {
            if (!messagesEl) return null;
            const placeholder = messagesEl.querySelector('[data-dock-placeholder]');
            if (placeholder) placeholder.remove();
            const bubble = document.createElement('div');
            bubble.className = role === 'user'
                ? 'chat-dock-bubble chat-dock-bubble-user'
                : (role === 'error' ? 'chat-dock-bubble chat-dock-bubble-error' : 'chat-dock-bubble chat-dock-bubble-assistant');
            const sourceRefs = Array.isArray(meta?.source_refs) ? meta.source_refs : [];
            const refMap = new Map();
            sourceRefs.forEach(ref => {
                const idx = Number(ref?.index);
                if (Number.isInteger(idx) && idx > 0 && idx < 1000) refMap.set(idx, ref);
            });
            if (role === 'assistant' && refMap.size > 0) {
                bubbleSourceRefs.set(bubble, refMap);
                const textWrap = document.createElement('div');
                textWrap.className = 'chat-dock-bubble-text';
                const rawText = String(text || '');
                const parts = rawText.split(/(\[\d{1,3}\])/g);
                parts.forEach(part => {
                    const match = /^\[(\d{1,3})\]$/.exec(part);
                    const idx = match ? Number(match[1]) : null;
                    if (idx !== null && refMap.has(idx)) {
                        const ref = refMap.get(idx);
                        const pin = document.createElement('button');
                        pin.type = 'button';
                        pin.className = 'chat-dock-citation-pin';
                        pin.textContent = part;
                        pin.setAttribute('data-dock-citation-index', String(idx));
                        pin.setAttribute('aria-pressed', 'false');
                        pin.setAttribute('aria-label', 'Источник ' + idx + ': ' + (ref.title || ''));
                        pin.addEventListener('click', () => openDockInspector(ref, pin));
                        textWrap.append(pin);
                    } else if (part) {
                        textWrap.append(document.createTextNode(part));
                    }
                });
                bubble.append(textWrap);
                const strip = document.createElement('div');
                strip.className = 'chat-dock-citation-strip';
                if (meta?.strict_grounded) {
                    const badge = document.createElement('span');
                    badge.className = 'chat-dock-grounded-badge';
                    badge.textContent = 'Только по источникам';
                    strip.append(badge);
                }
                sourceRefs.forEach(ref => {
                    const chip = document.createElement('button');
                    chip.type = 'button';
                    chip.className = 'chat-dock-suggestion-btn chat-dock-citation-chip';
                    chip.setAttribute('data-dock-citation-index', String(ref.index));
                    chip.setAttribute('aria-pressed', 'false');
                    chip.textContent = '[' + ref.index + '] ' + (ref.title || ('Источник ' + ref.index));
                    chip.addEventListener('click', () => openDockInspector(ref, chip));
                    strip.append(chip);
                });
                bubble.append(strip);
            } else {
                bubble.textContent = text;
                if (role === 'assistant' && meta?.strict_grounded) {
                    const strip = document.createElement('div');
                    strip.className = 'chat-dock-citation-strip';
                    const badge = document.createElement('span');
                    badge.className = 'chat-dock-grounded-badge';
                    badge.textContent = 'Только по источникам';
                    strip.append(badge);
                    bubble.append(strip);
                }
            }
            messagesEl.append(bubble);
            if (Array.isArray(options) && options.length > 0) {
                const optWrap = document.createElement('div');
                optWrap.className = 'chat-dock-quick-replies';
                options.slice(0, 4).forEach(opt => {
                    const label = typeof opt === 'string' ? opt : '';
                    if (!label) return;
                    const optBtn = document.createElement('button');
                    optBtn.type = 'button';
                    optBtn.className = 'chat-dock-suggestion-btn';
                    optBtn.textContent = label;
                    optBtn.setAttribute('data-dock-suggestion', '');
                    optBtn.setAttribute('data-prompt', label);
                    optWrap.append(optBtn);
                });
                messagesEl.append(optWrap);
            }
            messagesEl.scrollTop = messagesEl.scrollHeight;
            return bubble;
        }

        function applyDockContext(ctx) {
            const rawType = (ctx && ctx.contextType) || '';
            const rawId = (ctx && ctx.contextId) || '';
            const isEntityContext = Boolean(rawType && rawType !== 'page' && rawId);
            const cType = isEntityContext ? rawType : '';
            const cId = isEntityContext ? rawId : '';
            const pageContext = !ctx?.cleared && ctx?.pageContext === 'new_task' ? 'new_task' : '';
            const boundary = (ctx && ctx.boundary) || 'cloud';
            const title = (ctx && ctx.title) || document.getElementById('page-heading')?.textContent?.trim() || 'Текущая страница';
            const summary = (ctx && ctx.summary) || '';
            if (dockTitleEl) {
                dockTitleEl.textContent = (ctx && ctx.heading) || defaultDockHeading;
            }

            if (typeInput) typeInput.value = cType;
            if (idInput) idInput.value = cId;
            if (pageContextInput) pageContextInput.value = pageContext;
            if (boundaryInput) boundaryInput.value = boundary;
            if (conversationInput) conversationInput.value = taskConversationValue(readPageDockData());
            if (draftInput) draftInput.value = (!ctx?.cleared && ctx && typeof ctx.draftText === 'string') ? ctx.draftText : '';

            if (chipEl) {
                chipEl.hidden = Boolean(ctx && ctx.cleared);
                if (chipTypeEl) chipTypeEl.textContent = cType === 'analytics' ? 'Анализ:' : 'Контекст страницы:';
                if (chipTitleEl) chipTitleEl.textContent = title;
                if (chipSummaryEl) {
                    chipSummaryEl.textContent = summary;
                    chipSummaryEl.hidden = !summary;
                }
            }
            if (boundaryBadge) {
                // Routing jargon stays out of the UI: only a restricted route needs a label.
                const label = boundary === 'local_only'
                    ? 'Локальный контур'
                    : (boundary === 'company' ? 'Корпоративный контур' : '');
                boundaryBadge.hidden = !label;
                boundaryBadge.textContent = label;
                boundaryBadge.setAttribute('data-boundary', boundary);
            }
            const blocked = Boolean(!ctx?.cleared && boundary !== 'cloud');
            if (refusalAlert) refusalAlert.hidden = !blocked;
            if (sendBtn) sendBtn.disabled = blocked || dockPending;

            const suggestions = ctx?.cleared ? [] : ((ctx && ctx.suggestions) || []);
            renderSuggestions(suggestions, blocked);

            if (openFullLink) {
                const url = new URL('/web/chat', window.location.origin);
                if (!ctx?.cleared && cType && cId) {
                    url.searchParams.set('context_type', cType);
                    url.searchParams.set('context_id', cId);
                    url.searchParams.set('boundary', boundary);
                }
                if (!ctx?.cleared && pageContext) {
                    url.searchParams.set('page_context', pageContext);
                }
                const conversationValue = taskConversationValue(readPageDockData());
                if (conversationValue) url.searchParams.set('conversation', conversationValue);
                openFullLink.href = url.pathname + url.search;
            }
        }

        function detectPageContext(trigger) {
            const pageData = readPageDockData();
            const liveDraft = readLiveDraftProvider();
            const triggerSuggestions = safeJsonParse(trigger?.getAttribute('data-context-suggestions'), null);
            const hasTriggerContext = Boolean(
                trigger && (
                    trigger.hasAttribute('data-context-id') ||
                    trigger.hasAttribute('data-page-context') ||
                    trigger.hasAttribute('data-context-title') ||
                    Array.isArray(triggerSuggestions)
                )
            );
            const source = hasTriggerContext
                ? trigger
                : (todayDock ? null : document.querySelector('[data-object-context], [data-evidence-trigger][data-evidence-context-id]'));
            const defaultSuggestions = Array.isArray(triggerSuggestions) && triggerSuggestions.length
                ? triggerSuggestions
                : (typeof pageData?.task_chat_authorized === 'boolean'
                    ? (pageData.task_chat_authorized ? pageData.suggestions : [])
                    : (liveDraft && Array.isArray(liveDraft.suggestions) && liveDraft.suggestions.length)
                    ? liveDraft.suggestions
                    : ((pageData && Array.isArray(pageData.suggestions) && pageData.suggestions.length)
                        ? pageData.suggestions
                        : readSectionDefaults()));
            const draftText = liveDraft && typeof liveDraft.draftText === 'string' ? liveDraft.draftText : '';
            const customHeading = trigger?.getAttribute('data-dock-heading') || '';
            if (source) {
                const rawType = source.getAttribute('data-context-type') || source.getAttribute('data-evidence-context-type') || '';
                const rawId = source.getAttribute('data-context-id') || source.getAttribute('data-evidence-context-id') || '';
                const rawPageContext = source.getAttribute('data-page-context') || pageData?.page_context || '';
                return {
                    heading: customHeading,
                    contextType: rawType || (pageData?.context_type || ''),
                    contextId: rawId || (pageData?.context_id || ''),
                    pageContext: rawPageContext,
                    boundary: source.getAttribute('data-boundary') || source.getAttribute('data-evidence-boundary') || pageData?.boundary || 'cloud',
                    title: source.getAttribute('data-context-title') || (liveDraft && liveDraft.title) || source.getAttribute('data-evidence-title') || pageData?.title || document.getElementById('page-heading')?.textContent?.trim() || 'Объект',
                    summary: source.getAttribute('data-context-summary') || (liveDraft && liveDraft.summary) || pageData?.summary || '',
                    draftText: draftText,
                    suggestions: defaultSuggestions,
                };
            }
            return {
                heading: customHeading,
                contextType: pageData?.context_type || 'page',
                contextId: pageData?.context_id || '',
                pageContext: pageData?.page_context || '',
                boundary: pageData?.boundary || 'cloud',
                title: (liveDraft && liveDraft.title) || pageData?.title || document.getElementById('page-heading')?.textContent?.trim() || 'Текущая страница',
                summary: (liveDraft && liveDraft.summary) || pageData?.summary || '',
                draftText: draftText,
                suggestions: defaultSuggestions,
            };
        }

        async function submitDockAjax(promptText) {
            if (!formEl || dockPending) return;
            const boundary = boundaryInput?.value || 'cloud';
            if (boundary !== 'cloud') {
                if (refusalAlert) refusalAlert.hidden = false;
                if (sendBtn) sendBtn.disabled = true;
                return;
            }
            const text = String(promptText || '').trim();
            if (!text) return;

            dockPending = true;
            if (sendBtn) sendBtn.disabled = true;
            setSuggestionsDisabled(true);

            appendDockBubble('user', text);
            const loadingBubble = appendDockBubble('assistant', 'Агент готовит ответ…');

            try {
                if (draftInput && chipEl && !chipEl.hidden) {
                    const freshDraft = readLiveDraftProvider();
                    if (freshDraft && typeof freshDraft.draftText === 'string') {
                        draftInput.value = freshDraft.draftText;
                    }
                }
                const body = new FormData(formEl);
                body.set('text', text);
                if (!typeInput?.value || !idInput?.value) {
                    body.delete('context_type');
                    body.delete('context_id');
                    body.set('boundary', 'cloud');
                }
                if (!pageContextInput?.value) body.delete('page_context');
                if (!conversationInput?.value) body.delete('conversation');
                if (!draftInput?.value) body.delete('draft_context');
                if (strictGroundedInput?.checked) body.set('strict_grounded', '1');
                else body.delete('strict_grounded');
                const response = await fetch(formEl.getAttribute('action') || '/web/chat', {
                    method: 'POST',
                    body: body,
                    credentials: 'same-origin',
                    headers: {
                        'X-Requested-With': 'XMLHttpRequest',
                        'Accept': 'application/json',
                    },
                });
                const payload = await response.json().catch(() => null);
                if (loadingBubble) loadingBubble.remove();
                if (!response.ok) {
                    const errMsg = (payload?.error || payload?.detail) || 'Не удалось получить ответ агента. Попробуйте ещё раз.';
                    appendDockBubble('error', errMsg);
                } else {
                    const msgs = Array.isArray(payload?.messages) ? payload.messages : [];
                    const lastAssistant = [...msgs].reverse().find(m => m && m.role === 'assistant');
                    if (lastAssistant) {
                        const replyRefs = Array.isArray(lastAssistant.source_refs) && lastAssistant.source_refs.length
                            ? lastAssistant.source_refs
                            : (Array.isArray(payload?.source_refs) ? payload.source_refs : []);
                        appendDockBubble('assistant', lastAssistant.content || 'Готово.', lastAssistant.options || [], {
                            source_refs: replyRefs,
                            strict_grounded: Boolean(lastAssistant.strict_grounded || payload?.strict_grounded),
                        });
                    } else if (payload?.warning) {
                        appendDockBubble('assistant', payload.warning);
                    } else {
                        appendDockBubble('assistant', 'Сообщение отправлено в общий чат.');
                    }
                    if (inputEl) inputEl.value = '';
                }
            } catch (_) {
                if (loadingBubble) loadingBubble.remove();
                appendDockBubble('error', 'Ошибка сети при обращении к агенту. Попробуйте ещё раз.');
            } finally {
                dockPending = false;
                const stillBlocked = Boolean((boundaryInput?.value || 'cloud') !== 'cloud');
                if (sendBtn) sendBtn.disabled = stillBlocked;
                setSuggestionsDisabled(stillBlocked);
            }
        }

        let dockCloseTimer = null;
        let dockClosing = false;
        const prefersReducedMotion = () => Boolean(
            typeof window.matchMedia === 'function' &&
            window.matchMedia('(prefers-reduced-motion: reduce)').matches
        );

        function openDock(launcher) {
            activeLauncher = launcher || toggleBtn;
            applyDockContext(detectPageContext(launcher));
            if (dockCloseTimer) {
                clearTimeout(dockCloseTimer);
                dockCloseTimer = null;
            }
            dockClosing = false;
            // The shared shell owns scroll depth, launcher hand-off, aria-expanded
            // and close cleanup once the dock announces its opening.
            dock.shellLauncher = activeLauncher;
            if (!dock.open) {
                dock.classList.remove('is-open', 'is-closing');
            closeDockInspector();
                if (typeof dock.showModal === 'function') dock.showModal();
                else dock.setAttribute('open', '');
                if (prefersReducedMotion()) {
                    dock.classList.add('is-open');
                } else {
                    void dock.offsetWidth;
                    requestAnimationFrame(() => {
                        if (dock.open && !dockClosing) dock.classList.add('is-open');
                    });
                }
                dock.dispatchEvent(new CustomEvent('app:shell-dialog-open', { detail: { dialog: dock }, bubbles: true }));
            } else {
                dock.classList.remove('is-closing');
                dock.classList.add('is-open');
            }
            toggleBtn.setAttribute('aria-expanded', 'true');
            if (inputEl && !sendBtn?.disabled && !window.matchMedia?.('(pointer: coarse)').matches) {
                inputEl.focus();
            } else {
                dock.querySelector('[data-chat-dock-close]')?.focus();
            }
        }

        function closeDock() {
            if (typeof dock.close === 'function' && dock.open) {
                if (prefersReducedMotion()) {
                    dock.close();
                    return;
                }
                if (dockClosing) return;
                dockClosing = true;
                dock.classList.remove('is-open');
                dock.classList.add('is-closing');
                const finishClose = () => {
                    if (!dockClosing) return;
                    if (dockCloseTimer) {
                        clearTimeout(dockCloseTimer);
                        dockCloseTimer = null;
                    }
                    dock.removeEventListener('transitionend', onTransitionEnd);
                    if (dock.open) dock.close();
                };
                const onTransitionEnd = (event) => {
                    if (event.target === dock && event.propertyName === 'transform') finishClose();
                };
                dock.addEventListener('transitionend', onTransitionEnd);
                dockCloseTimer = window.setTimeout(finishClose, 320);
            } else {
                dock.classList.remove('is-open', 'is-closing');
                dock.removeAttribute('open');
                dock.dispatchEvent(new Event('close'));
            }
        }

        toggleBtn.addEventListener('click', function(event) {
            event.preventDefault();
            openDock(toggleBtn);
        });

        document.addEventListener('click', function(event) {
            const trigger = event.target.closest('[data-ask-agent-trigger]');
            if (trigger) {
                event.preventDefault();
                if (dock.open) return;
                openDock(trigger);
                return;
            }
            const suggestionBtn = event.target.closest('[data-dock-suggestion]');
            if (suggestionBtn && dock.contains(suggestionBtn)) {
                event.preventDefault();
                const prompt = suggestionBtn.getAttribute('data-prompt') || suggestionBtn.textContent || '';
                if (todayDock || readPageDockData()?.task_chat_authorized === true) {
                    // Quick questions on Today and on a task prepare the composer, never send.
                    if (!inputEl || dockPending || (boundaryInput?.value || 'cloud') !== 'cloud') return;
                    if (!inputEl.value.split('\n').includes(prompt)) {
                        inputEl.value += (inputEl.value && !inputEl.value.endsWith('\n') ? '\n' : '') + prompt;
                        inputEl.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                    inputEl.focus();
                } else if (typeof window !== 'undefined' && typeof window.fetch === 'function') {
                    submitDockAjax(prompt);
                } else if (inputEl) {
                    inputEl.value = prompt;
                    inputEl.focus();
                }
            }
        });

        dock.querySelector('[data-chat-dock-close]')?.addEventListener('click', function(event) {
            event.preventDefault();
            closeDock();
        });

        dock.addEventListener('keydown', function(event) {
            if (event.key === 'Escape') {
                event.preventDefault();
                closeDock();
            }
        });

        dock.addEventListener('close', function() {
            if (dockCloseTimer) {
                clearTimeout(dockCloseTimer);
                dockCloseTimer = null;
            }
            dockClosing = false;
            dock.classList.remove('is-open', 'is-closing');
            toggleBtn.setAttribute('aria-expanded', 'false');
        });

        removeChipBtn?.addEventListener('click', function() {
            applyDockContext({ cleared: true, boundary: 'cloud' });
        });

        inspectorCloseBtn?.addEventListener('click', function() {
            closeDockInspector();
        });

        inspectorAskBtn?.addEventListener('click', function() {
            if (!activeInspectedRef || activeInspectedRef.revoked || !inputEl) return;
            const title = activeInspectedRef.title || ('источник [' + activeInspectedRef.index + ']');
            inputEl.value = `Проверь подробнее факт из источника [${activeInspectedRef.index}] («${title}»): какие детали, даты и ограничения там есть?`;
            inputEl.dispatchEvent(new Event('input', { bubbles: true }));
            inputEl.focus();
        });

        window.addEventListener('app:ask-agent-fact', function(event) {
            const detail = event?.detail || {};
            if (!detail.prompt) return;
            openDock(toggleBtn);
            if (detail.sourceRef) {
                openDockInspector(detail.sourceRef, null);
            }
            if (inputEl && !sendBtn?.disabled) {
                inputEl.value = String(detail.prompt);
                inputEl.dispatchEvent(new Event('input', { bubbles: true }));
                inputEl.focus();
            }
        });

        formEl?.addEventListener('submit', function(event) {
            const boundary = boundaryInput?.value || 'cloud';
            if (boundary !== 'cloud') {
                event.preventDefault();
                if (refusalAlert) refusalAlert.hidden = false;
                if (sendBtn) sendBtn.disabled = true;
                return;
            }
            if (typeof window !== 'undefined' && typeof window.fetch === 'function' && messagesEl) {
                event.preventDefault();
                submitDockAjax(inputEl ? inputEl.value : '');
            }
        });
    }

    function boot() {
        initContextPanel();
        initChatDock();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
