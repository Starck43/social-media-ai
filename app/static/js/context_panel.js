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
        const sidebarEl = dock.querySelector('[data-dock-context-sidebar]');
        const sidebarTitleEl = dock.querySelector('[data-dock-sidebar-title]');
        const sidebarBodyEl = dock.querySelector('[data-dock-sidebar-body]');
        const sidebarToggleBtn = dock.querySelector('[data-dock-sidebar-toggle]');
        const sidebarCloseBtn = dock.querySelector('[data-dock-sidebar-close]');

        function safeDockHref(raw) {
            if (!raw || typeof raw !== 'string') return '';
            const trimmed = raw.trim();
            if (trimmed.startsWith('/')) return trimmed;
            try {
                const parsed = new URL(trimmed, window.location.origin);
                if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return parsed.href;
            } catch (_) { /* ignore invalid */ }
            return '';
        }

        function setDockSidebarOpen(open) {
            if (!sidebarEl) return;
            sidebarEl.hidden = !open;
            dock.classList.toggle('is-sidebar-open', Boolean(open));
            if (sidebarToggleBtn) sidebarToggleBtn.setAttribute('aria-expanded', String(Boolean(open)));
        }

        function renderDockSidebar(pageData) {
            if (!sidebarEl || !sidebarBodyEl || !sidebarToggleBtn) return;
            sidebarBodyEl.replaceChildren();
            const mem = pageData?.memory_sidebar;
            const briefPrios = Array.isArray(pageData?.brief_priorities) ? pageData.brief_priorities : [];
            const stepPreview = pageData?.step_preview;
            const teamRules = Array.isArray(mem?.team) ? mem.team : [];
            const personalRules = Array.isArray(mem?.personal) ? mem.personal : [];
            const hasMemory = teamRules.length > 0 || personalRules.length > 0 || briefPrios.length > 0;
            const hasSteps = Boolean(stepPreview && Array.isArray(stepPreview.steps) && stepPreview.steps.length > 0);
            const hasAny = hasMemory || hasSteps;
            sidebarToggleBtn.hidden = !hasAny;
            if (!hasAny) {
                setDockSidebarOpen(false);
                return;
            }
            if (hasSteps) {
                if (sidebarTitleEl) sidebarTitleEl.textContent = stepPreview.title || 'Превью шагов сценария';
                const list = document.createElement('ol');
                list.className = 'chat-dock-sidebar-list';
                for (const step of stepPreview.steps) {
                    const li = document.createElement('li');
                    li.className = 'chat-dock-sidebar-item';
                    const head = document.createElement('strong');
                    head.textContent = step.label || step.kind || 'Шаг';
                    const desc = document.createElement('p');
                    desc.textContent = step.summary || '';
                    li.append(head, desc);
                    list.append(li);
                }
                sidebarBodyEl.append(list);
            } else {
                if (sidebarTitleEl) sidebarTitleEl.textContent = 'Память и утренний бриф';
                if (briefPrios.length) {
                    const h = document.createElement('p');
                    h.className = 'chat-dock-sidebar-kicker';
                    h.textContent = 'Приоритеты брифа';
                    sidebarBodyEl.append(h);
                    const list = document.createElement('ol');
                    list.className = 'chat-dock-sidebar-list';
                    for (const p of briefPrios) {
                        const li = document.createElement('li');
                        li.className = 'chat-dock-sidebar-item';
                        const href = safeDockHref(p.source_href);
                        if (href) {
                            const a = document.createElement('a');
                            a.href = href;
                            a.className = 'chat-dock-sidebar-link';
                            a.textContent = `#${p.rank || ''} ${p.title || ''}`.trim();
                            li.append(a);
                        } else {
                            const span = document.createElement('strong');
                            span.textContent = `#${p.rank || ''} ${p.title || ''}`.trim();
                            li.append(span);
                        }
                        if (p.source_label) {
                            const meta = document.createElement('p');
                            meta.textContent = p.source_label;
                            li.append(meta);
                        }
                        list.append(li);
                    }
                    sidebarBodyEl.append(list);
                }
                const appendMemGroup = (heading, items) => {
                    if (!items.length) return;
                    const h = document.createElement('p');
                    h.className = 'chat-dock-sidebar-kicker';
                    h.textContent = heading;
                    sidebarBodyEl.append(h);
                    const ul = document.createElement('ul');
                    ul.className = 'chat-dock-sidebar-list';
                    for (const item of items) {
                        const li = document.createElement('li');
                        li.className = 'chat-dock-sidebar-item';
                        const badge = document.createElement('span');
                        badge.className = 'chat-dock-sidebar-cat';
                        badge.textContent = item.category_label || 'Правило';
                        const text = document.createElement('p');
                        text.textContent = item.rule_text || '';
                        li.append(badge, text);
                        ul.append(li);
                    }
                    sidebarBodyEl.append(ul);
                };
                appendMemGroup('Командная память', teamRules.filter(r => r.is_active !== false));
                appendMemGroup('Личная память', personalRules.filter(r => r.is_active !== false));
            }
            const wideScreen = typeof window.matchMedia === 'function' && window.matchMedia('(min-width: 64rem)').matches;
            setDockSidebarOpen(wideScreen);
        }

        sidebarToggleBtn?.addEventListener('click', () => setDockSidebarOpen(sidebarEl?.hidden));
        sidebarCloseBtn?.addEventListener('click', () => setDockSidebarOpen(false));
        document.addEventListener('chat-dock:update-sidebar', (event) => {
            if (event?.detail) renderDockSidebar(event.detail);
        });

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

        function appendDockBubble(role, text, options) {
            if (!messagesEl) return null;
            const placeholder = messagesEl.querySelector('[data-dock-placeholder]');
            if (placeholder) placeholder.remove();
            const bubble = document.createElement('div');
            bubble.className = role === 'user'
                ? 'chat-dock-bubble chat-dock-bubble-user'
                : (role === 'error' ? 'chat-dock-bubble chat-dock-bubble-error' : 'chat-dock-bubble chat-dock-bubble-assistant');
            bubble.textContent = text;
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
                        appendDockBubble('assistant', lastAssistant.content || 'Готово.', lastAssistant.options || []);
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
            renderDockSidebar(readPageDockData());
            if (dockCloseTimer) {
                clearTimeout(dockCloseTimer);
                dockCloseTimer = null;
            }
            dockClosing = false;
            // The shared shell owns scroll depth, launcher hand-off, aria-expanded
            // and close cleanup once the dock announces its opening.
            dock.shellLauncher = activeLauncher;
            if (!dock.open) {
                dock.classList.remove('is-open', 'is-closing', 'is-sidebar-open');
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
                dock.classList.remove('is-open', 'is-closing', 'is-sidebar-open');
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
            dock.classList.remove('is-open', 'is-closing', 'is-sidebar-open');
            toggleBtn.setAttribute('aria-expanded', 'false');
        });

        removeChipBtn?.addEventListener('click', function() {
            applyDockContext({ cleared: true, boundary: 'cloud' });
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
