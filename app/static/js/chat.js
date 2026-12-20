if (typeof window !== 'undefined' && window.parent !== window) {
    window.__pendingTaskEditorPrompt = null;
    window.addEventListener('message', (event) => {
        if (event.origin !== window.location.origin || event.source !== window.parent ||
            event.data?.type !== 'task-editor-prompt' || typeof event.data.text !== 'string') return;
        window.__pendingTaskEditorPrompt = event.data.text;
    });
}

function chatApp() {
        return {
            panelOpen: true,
            workspaceTab: 'context',
            panelLoading: false,
            panelError: '',
            panelRequest: 0,
            panelData: { decisions: [], runs: [], materials: [] },
            evidenceContext: window.__chatEvidenceContext || null,
            workspaceCards: [],
            workspaceCardsLoading: false,
            workspaceCardsError: '',
            modalTitle: '',
            modalLoading: false,
            modalError: '',
            workspaceTasks: [],
            workspaceSearch: '',
            workspaceOffset: 0,
            workspaceNextOffset: null,
            workspaceListLoading: false,
            workspaceListError: '',
            workspaceTask: null,
            workspaceTaskId: null,
            workspaceTaskLoading: false,
            workspaceTaskError: '',
            workspaceCheckedAt: '',
            workspaceListRequest: 0,
            workspaceTaskRequest: 0,
            // P22-T14: the selected conversation. The client only names it; the
            // server decides whether it exists and what its transcript is.
            conversation: window.__chatConversation || {value: 'main', title: 'Основной чат', available: true},
            savedCursor: window.__chatSavedCursor || null,
            conversationTabs: window.__chatConversationTabs || [],
            conversationRequest: 0,
            conversationLoading: false,
            savedTask: window.__chatSavedTask || null,
            isEmbedded: new URLSearchParams(window.location.search).get('embedded') === '1' || window.parent !== window,
            sendToken: 0,
            awaitingConfirmation: Boolean(window.__chatAwaitingConfirmation),
            attachmentPolicy: window.__chatAttachmentPolicy || null,
            modelSaving: false,
            modelUnsynced: false,
            attachments: [],
            attachmentUploading: false,
            attachmentSeq: 0,
            draftNotice: '',
            pending: false,
            sending: false,
            abortController: null,
            notice: '',
            autoScroll: true,
            messages: [],
            older: window.__chatOlder || null,
            paging: false,
            connectorSearch: window.__chatConnectorSearch || { enabled: false, devices: [] },
            connectorDeviceId: String((window.__chatConnectorSearch?.devices || [])[0]?.id || ''),
            connectorReferences: [],
            connectorSearchPending: false,
            connectorSearchError: '',
            connectorSearchPartial: false,
            thinkingSeconds: 0,
            thinkingTimer: null,
            starters: [
                { icon: '📊', title: 'Сводка за неделю', hint: 'Главные темы и активность', text: 'Сводка за неделю' },
                { icon: '🗂️', title: 'Мои источники', hint: 'Что сейчас собирается', text: 'Покажи мои источники' },
                { icon: '🔎', title: 'Разовый сбор и анализ', hint: 'Уточним охват и покажем план', text: 'Хочу разово собрать и проанализировать недавние публикации о ремонте в Казани. Исключи рекламу, покажи ссылки и причины. Сначала уточни источники, период и ограничения.' },
                { icon: '⏰', title: 'Новое расписание', hint: 'Регулярная задача с подтверждением', text: 'Хочу настроить регулярный сбор и анализ. Сначала уточни цель, источники, период, результат и ограничения, покажи расписание и дождись моего подтверждения.' },
                { icon: '📈', title: 'Статус и результаты', hint: 'Продолжить с задачей или запуском', text: 'Покажи статус и доступные результаты задачи, которую мы обсуждали, и предложи, что проверить дальше.' },
                { icon: '✨', title: 'Возможности', hint: 'Команды и примеры', text: '/help' },
            ],
            csrf: document.querySelector('input[name="_csrf"]')?.value || '',

            init() {
                try {
                    this.panelOpen = sessionStorage.getItem('chat.workspace.panel') !== 'closed';
                    const savedTab = sessionStorage.getItem('chat.workspace.tab');
                    if (['context', 'decisions', 'runs', 'materials'].includes(savedTab)) this.workspaceTab = savedTab;
                } catch (_) { /* Storage may be unavailable in private sessions. */ }
                // A direct ?embedded=1 URL has no panel toggle either. Keep the
                // standalone preference intact and the transcript unobstructed.
                if (this.isEmbedded) this.panelOpen = false;
                if (window.parent !== window) {
                    const acceptPrompt = (promptText) => {
                        if (typeof promptText !== 'string' || !promptText.trim()) return;
                        if (this.conversation?.kind !== 'task' || this.pending || this.awaitingConfirmation) return;
                        this.$nextTick(() => {
                            if (this.$refs.input?.value.trim()) return;
                            this.$refs.input.value = promptText.slice(0, 1000);
                            this.resizeInput();
                            this.sendMessage();
                        });
                    };
                    if (window.__pendingTaskEditorPrompt) {
                        const queued = window.__pendingTaskEditorPrompt;
                        window.__pendingTaskEditorPrompt = null;
                        acceptPrompt(queued);
                    }
                    window.addEventListener('message', (event) => {
                        if (event.origin !== window.location.origin || event.source !== window.parent ||
                            event.data?.type !== 'task-editor-prompt' || typeof event.data.text !== 'string') return;
                        acceptPrompt(event.data.text);
                    });
                }
                this.syncCardsFromState();
                this.loadWorkspaceTasks();
                if (this.workspaceTab !== 'context') this.loadWorkspacePanel();
                // Event delegation for JSON copy buttons (added via x-html)
                document.addEventListener('click', (e) => {
                    const btn = e.target.closest('[data-copy-json]')
                    if (btn) {
                        const json = btn.getAttribute('data-copy-json')
                            
                        navigator.clipboard.writeText(json).then(() => {
                            const orig = btn.innerHTML
                            btn.innerHTML = '✓'
                            setTimeout(() => { btn.innerHTML = orig }, 1500)
                        }).catch(() => { this.notice = 'Не удалось скопировать. Выделите текст сообщения вручную.' })
                    }
                })
                // The page scrolls inside .shell-content, not window: listen there.
                this._scroller = this.scrollContainer();
                if (this._scroller && this._scroller.addEventListener) {
                    this._onScrollBound = () => {
                        this.onScroll();
                        const top = this._scroller.scrollTop;
                        if (top < this.lastTop && top < 100) this.loadOlder('messages');
                        this.lastTop = top;
                    };
                    const target = (this._scroller === document.scrollingElement || this._scroller === document.documentElement)
                        ? window
                        : this._scroller;
                    target.addEventListener('scroll', this._onScrollBound, { passive: true });
                    window.addEventListener('resize', this._onScrollBound);
                }
                if (typeof ResizeObserver !== 'undefined') {
                    this._chatResizeObserver = new ResizeObserver(() => this.onScroll());
                    if (this.$refs.messages) this._chatResizeObserver.observe(this.$refs.messages);
                    if (this.$refs.form) this._chatResizeObserver.observe(this.$refs.form);
                }
                // Initialize messages from server-rendered data
                this.messages = this.visibleMessages(window.__chatMessages || [])
                // Scroll to bottom on page load
                this.$nextTick(() => { this.scrollToBottom(); this.onScroll(); })
            },

            destroy() {
                this._chatResizeObserver?.disconnect();
                const target = this._scroller === document.scrollingElement || this._scroller === document.documentElement ? window : this._scroller;
                target?.removeEventListener('scroll', this._onScrollBound);
                window.removeEventListener('resize', this._onScrollBound);
                this.stopThinking();
            },
            toggleWorkspacePanel() {
                this.panelOpen = !this.panelOpen;
                try { sessionStorage.setItem('chat.workspace.panel', this.panelOpen ? 'open' : 'closed'); } catch (_) { /* Keep the panel usable without storage. */ }
                this.$nextTick(() => requestAnimationFrame(() => {
                    // Alpine's x-show schedules visibility in a frame. Focus only
                    // after the panel has entered or the stable toggle is available.
                    const target = this.panelOpen ? this.$refs.workspacePanel : this.$refs.panelToggle;
                    target?.focus();
                    this.onScroll();
                    if (this.panelOpen && !window.matchMedia('(min-width: 1200px)').matches) target?.scrollIntoView({block: 'start'});
                }));
            },
            openWorkspacePage(path, title, launcher = document.activeElement) {
                let url;
                try { url = new URL(path, window.location.origin); } catch (_) { return; }
                // Keep authentication and canonical page permission checks in the iframe.
                if (url.origin !== window.location.origin || !url.pathname.startsWith('/') || url.pathname.startsWith('/web/chat')) return;
                if (this.isEmbedded) {
                    (window.top || window).location.assign(url.href);
                    return;
                }
                url.searchParams.set('embedded', '1');
                this.modalTitle = title;
                this.modalLoading = true;
                this.modalError = '';
                this._modalLauncher = launcher;
                this.$refs.workspaceFrame.src = url.href;
                if (!this.$refs.workspaceDialog.open) this.$refs.workspaceDialog.showModal();
            },
            workspaceFrameLoaded() {
                const frame = this.$refs.workspaceFrame;
                if (!frame.hasAttribute('src')) return;
                this.modalLoading = false;
                try {
                    const doc = frame.contentDocument;
                    if (!doc || !frame.contentWindow.location.pathname.startsWith('/')) {
                        this.modalError = 'Страница недоступна. Проверьте вход и доступ к данным.';
                        return;
                    }
                    // Existing pages keep their scripts, forms, CSRF and permission checks.
                    // Hide only duplicate shell navigation inside this embedded document.
                    const style = doc.createElement('style');
                    style.textContent = '.shell-sidebar,.shell-drawer,.shell-page-heading,.shell-skip,.shell-guest-theme{display:none!important}.shell-layout{display:block!important}.shell-page{margin:0!important;min-width:0}.shell-content{padding:16px!important}';
                    doc.head.append(style);
                    doc.addEventListener('keydown', event => {
                        if (event.key === 'Escape' && !doc.querySelector('dialog[open]')) {
                            event.preventDefault();
                            this.$refs.workspaceDialog.close();
                        }
                    });
                } catch (_) { this.modalError = 'Не удалось открыть страницу в этом окне.'; }
            },
            workspaceModalClosed() {
                this.$refs.workspaceFrame.removeAttribute('src');
                this.modalLoading = false;
                this.modalError = '';
                const launcher = this._modalLauncher;
                this.$nextTick(() => (launcher?.isConnected && launcher.getClientRects().length ? launcher : this.$refs.input)?.focus());
                if (this.workspaceTaskId) this.refreshWorkspaceTask();
                this.loadWorkspaceTasks(this.workspaceOffset);
            },
            draftAction(text) {
                if (this.pending || this.awaitingConfirmation) return;
                const input = this.$refs.input;
                const existing = input.value.trim();
                input.value = existing ? input.value + '\n\n' + text : text;
                this.draftNotice = existing ? 'Запрос добавлен к вашему черновику. Проверьте перед отправкой.' : 'Запрос подготовлен. Уточните детали и отправьте.';
                this.resizeInput();
                input.focus();
                this.$nextTick(() => this.scrollToBottom());
            },
            async workspaceRead(url) {
                const response = await fetch(url, {headers: {'Accept': 'application/json'}, cache: 'no-store'});
                const data = await response.json();
                if (!response.ok) {
                    const error = new Error(data.error || 'Не удалось загрузить данные');
                    error.status = response.status;
                    throw error;
                }
                return data;
            },
            async loadWorkspaceTasks(offset = 0) {
                if (this.isEmbedded || !document.querySelector('[data-chat-task-picker]')) return;
                const request = ++this.workspaceListRequest;
                this.workspaceListLoading = true;
                this.workspaceListError = '';
                this.workspaceTasks = [];
                this.workspaceNextOffset = null;
                try {
                    const data = await this.workspaceRead('/web/chat/workspace/tasks?' + new URLSearchParams({search: this.workspaceSearch, offset}));
                    if (request !== this.workspaceListRequest) return;
                    this.workspaceTasks = data.tasks || [];
                    this.workspaceOffset = offset;
                    this.workspaceNextOffset = data.next_offset;
                } catch (error) {
                    if (request === this.workspaceListRequest) {
                        this.workspaceListError = error.status === 403 ? 'Доступ к задачам изменился.' : 'Не удалось загрузить задачи. Повторите попытку.';
                        if (error.status === 403) this.clearWorkspaceTask();
                    }
                } finally {
                    if (request === this.workspaceListRequest) this.workspaceListLoading = false;
                }
            },
            async selectWorkspaceTask(id) {
                if (this.pending || this.awaitingConfirmation) return;
                this.clearWorkspaceTask();
                if (this.isEmbedded || typeof id !== 'string' || !/^task:[1-9][0-9]*$/.test(id)) return;
                await this.selectConversation(id);
            },
            clearWorkspaceTask() {
                if (this.pending || this.awaitingConfirmation) return;
                ++this.workspaceTaskRequest;
                this.workspaceTaskId = null;
                this.workspaceTask = null;
                this.workspaceTaskError = '';
                this.workspaceCheckedAt = '';
                this.workspaceTaskLoading = false;
                this.syncCardsFromState();
            },
            async refreshWorkspaceTask() {
                if (!this.workspaceTaskId) return;
                const id = this.workspaceTaskId;
                const request = ++this.workspaceTaskRequest;
                this.workspaceTaskLoading = true;
                this.workspaceTaskError = '';
                // Do not keep stale plan/results visible after access changes.
                this.workspaceTask = null;
                this.workspaceCheckedAt = '';
                this.syncCardsFromState();
                try {
                    const data = await this.workspaceRead('/web/chat/workspace/tasks/' + id);
                    if (request !== this.workspaceTaskRequest || id !== this.workspaceTaskId) return;
                    this.workspaceTask = data;
                    this.workspaceCheckedAt = new Date().toLocaleTimeString('ru-RU');
                    this.workspaceCardsError = '';
                    this.syncCardsFromState();
                } catch (error) {
                    if (request === this.workspaceTaskRequest) {
                        this.workspaceTaskError = [403, 404].includes(error.status) ? 'Задача больше недоступна. Снимите выбор или выберите другую.' : 'Не удалось обновить задачу. Повторите попытку.';
                        this.syncCardsFromState();
                    }
                } finally {
                    if (request === this.workspaceTaskRequest) this.workspaceTaskLoading = false;
                }
            },
            handleWorkspaceTabKey(event) {
                const tabs = Array.from(event.currentTarget.querySelectorAll('[data-workspace-tab]'));
                const current = tabs.indexOf(event.target);
                if (current < 0) return;
                const nextIndex = {
                    ArrowLeft: (current + tabs.length - 1) % tabs.length,
                    ArrowRight: (current + 1) % tabs.length,
                    Home: 0,
                    End: tabs.length - 1,
                }[event.key];
                if (!Number.isInteger(nextIndex)) return;
                event.preventDefault();
                tabs[nextIndex].focus();
            },
            selectWorkspaceTab(tab) {
                if (!['context', 'decisions', 'runs', 'materials'].includes(tab)) return;
                this.workspaceTab = tab;
                try { sessionStorage.setItem('chat.workspace.tab', tab); } catch (_) {}
                if (tab !== 'context') this.loadWorkspacePanel();
                else {
                    ++this.panelRequest;
                    this.panelLoading = false;
                    this.panelError = '';
                    this.panelData = { decisions: [], runs: [], materials: [] };
                }
            },
            async loadWorkspacePanel() {
                const request = ++this.panelRequest;
                this.panelLoading = true;
                this.panelError = '';
                this.panelData = { decisions: [], runs: [], materials: [] };
                try {
                    const params = new URLSearchParams();
                    if (this.workspaceTaskId) params.set('task_id', String(this.workspaceTaskId));
                    if (this.evidenceContext) {
                        params.set('context_type', this.evidenceContext.type || '');
                        params.set('context_id', String(this.evidenceContext.context_id || this.evidenceContext.id || ''));
                        params.set('boundary', this.evidenceContext.boundary || 'cloud');
                    }
                    const data = await this.workspaceRead('/web/chat/workspace/panel?' + params.toString());
                    if (request !== this.panelRequest) return;
                    this.panelData = {
                        decisions: data.decisions || [],
                        runs: data.runs || [],
                        materials: data.materials || [],
                    };
                } catch (error) {
                    if (request !== this.panelRequest) return;
                    this.panelError = [403, 404].includes(error.status)
                        ? 'Доступ к рабочему контексту изменился.'
                        : 'Не удалось загрузить рабочий контекст.';
                } finally {
                    if (request === this.panelRequest) this.panelLoading = false;
                }
            },
            syncCardsFromState() {
                const cards = [];
                if (this.workspaceTask) {
                    const snap = this.workspaceTask;
                    const taskUrl = snap.task_url || '/web/tasks';
                    cards.push({
                        id: 'plan_preview:task:' + snap.id,
                        card_type: 'plan_preview',
                        title: 'План задачи: ' + snap.name,
                        status: snap.plan_status || 'unavailable',
                        summary: snap.plan?.goal || 'План задачи',
                        authoritative_ref: 'agent_task:' + snap.id,
                        authoritative_url: taskUrl,
                        actions: [
                            { kind: 'link', label: 'Открыть страницу задачи', href: taskUrl },
                        ],
                    });
                    if (snap.latest) {
                        if (['pending', 'running'].includes(snap.latest.status) || snap.latest.progress) {
                            cards.push({
                                id: 'progress:task:' + snap.id,
                                card_type: 'progress',
                                title: 'Выполнение: ' + snap.name,
                                status: snap.latest.status || 'running',
                                progress: snap.latest.progress || null,
                                authoritative_ref: 'agent_task:' + snap.id,
                                authoritative_url: taskUrl,
                                actions: [
                                    { kind: 'link', label: 'Управление запуском', href: taskUrl },
                                ],
                            });
                        }
                        cards.push({
                            id: 'result:task:' + snap.id,
                            card_type: 'result',
                            title: 'Результат: ' + snap.name,
                            status: snap.latest.status || 'unknown',
                            limitations: snap.latest.coverage === 'partial_or_bounded' ? 'Охват ограничен параметрами запуска; полнота данных не подтверждена.' : '',
                            authoritative_ref: 'agent_task:' + snap.id,
                            authoritative_url: taskUrl,
                            actions: [
                                { kind: 'link', label: 'Открыть результаты', href: taskUrl },
                            ],
                        });
                    }
                }
                if (this.evidenceContext) {
                    const ctx = this.evidenceContext;
                    const kind = ctx.type || ctx.context_type || 'knowledge';
                    const cid = ctx.context_id || ctx.id || '';
                    const cardType = ['document', 'communication'].includes(kind) ? 'draft' : 'result';
                    const authUrl = this.evidenceContextPageUrl() || '/knowledge';
                    cards.push({
                        id: cardType + ':' + kind + ':' + cid,
                        card_type: cardType,
                        title: ctx.title || ('Объект #' + cid),
                        status: ctx.is_local_only || ctx.boundary === 'local_only' ? 'local_only' : (ctx.status || 'ready'),
                        summary: ctx.excerpt || '',
                        limitations: ctx.extraction_limit_note || '',
                        authoritative_ref: ctx.ref || (kind + ':' + cid),
                        authoritative_url: authUrl,
                        actions: [
                            { kind: 'link', label: 'Открыть страницу', href: authUrl },
                        ],
                    });
                }
                this.workspaceCards = cards;
            },
            async refreshWorkspaceCards() {
                this.workspaceCardsLoading = true;
                this.workspaceCardsError = '';
                try {
                    const params = new URLSearchParams();
                    if (this.workspaceTaskId) params.set('task_id', String(this.workspaceTaskId));
                    if (this.evidenceContext) {
                        params.set('context_type', this.evidenceContext.type || '');
                        params.set('context_id', String(this.evidenceContext.context_id || this.evidenceContext.id || ''));
                        params.set('boundary', this.evidenceContext.boundary || 'cloud');
                    }
                    const data = await this.workspaceRead('/web/chat/workspace/cards?' + params.toString());
                    this.workspaceCards = data.cards || [];
                } catch (error) {
                    this.workspaceCards = [];
                    this.workspaceCardsError = [403, 404].includes(error.status)
                        ? 'Связанная запись больше недоступна или доступ к ней изменился.'
                        : 'Не удалось обновить карточку из сервиса.';
                } finally {
                    this.workspaceCardsLoading = false;
                }
            },
            async clearEvidenceContext() {
                if (this.pending || this.awaitingConfirmation) return;
                this.evidenceContext = null;
                window.__chatEvidenceContext = null;
                this.workspaceCardsError = '';
                this.syncCardsFromState();
                try {
                    await fetch('/web/chat/context/clear', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json',
                        },
                        body: new URLSearchParams({ '_csrf': this.csrf }),
                    });
                } catch (_) {
                    // Best-effort session clear
                }
            },
            activeBoundary() {
                return this.evidenceContext?.boundary || 'cloud';
            },
            isLocalOnlyBlocked() {
                if (this.awaitingConfirmation) return false;
                const b = this.activeBoundary();
                return Boolean(this.evidenceContext && b !== 'cloud');
            },
            contextTypeLabel(type) {
                return ({
                    task: 'Задача',
                    communication: 'Переписка',
                    contact: 'Контакт',
                    document: 'Документ',
                    case: 'Кейс',
                    analytics: 'Анализ',
                    followup: 'Напоминание',
                    knowledge: 'База знаний',
                })[type] || 'Контекст';
            },
            evidenceContextPageUrl() {
                if (!this.evidenceContext) return '';
                const kind = this.evidenceContext.type || this.evidenceContext.context_type || '';
                const id = this.evidenceContext.id || this.evidenceContext.context_id || '';
                if (this.evidenceContext.href) return this.evidenceContext.href;
                if (kind === 'document' && id) return '/documents/' + id;
                if (kind === 'contact' && id) return '/contacts/' + id;
                if (kind === 'task') return '/web/tasks';
                if (kind === 'communication') return '/web/communications';
                if (kind === 'case') return '/cases';
                if (kind === 'followup') {
                    const value = this.evidenceContext.boundary || this.evidenceContext.data_boundary;
                    const boundary = ['local_only', 'company', 'cloud'].includes(value) ? value : 'cloud';
                    const anchor = /^[0-9]+$/.test(id) ? '#evidence-followup-' + id : '';
                    return '/knowledge/followups?boundary=' + boundary + anchor;
                }
                return '/knowledge';
            },
            cardTypeLabel(cardType) {
                return ({
                    plan_preview: 'План',
                    decision: 'Решение',
                    progress: 'В работе',
                    result: 'Результат',
                    draft: 'Черновик',
                    brief: 'Сводка',
                })[cardType] || 'Карточка';
            },
            cardStatusLabel(status) {
                return ({
                    available: 'Доступен',
                    ready: 'Актуально',
                    pending: 'Ожидает',
                    running: 'Выполняется',
                    done: 'Готово',
                    failed: 'Ошибка',
                    local_only: 'Только локально',
                    unavailable: 'Недоступно',
                    unknown: 'Неизвестно',
                })[status] || status || '';
            },
            workspaceContextBlocked() {
                return Boolean(!this.awaitingConfirmation && this.workspaceTaskId &&
                    (this.workspaceTaskLoading || this.workspaceTaskError));
            },
            workspacePlanNotice(status) {
                return ({legacy: 'Для этой задачи нет сохранённого плана.', source_access_required: 'Для просмотра плана нужен доступ к источникам.', scenario_access_required: 'Для просмотра плана нужен доступ к сценарию.', scope_changed: 'Источники изменились. Проверьте план задачи.', source_unavailable: 'Один из источников недоступен.'})[status] || 'План недоступен. Откройте подробности задачи.';
            },
            workspaceWindow(window) {
                if (!window) return 'Период не указан';
                return window.type === 'rolling' ? 'Последние ' + window.days + ' дн.' : (window.start || 'С начала') + ' — ' + (window.end || 'по текущую дату');
            },
            workspaceRunStatus(status) {
                return ({pending: 'В очереди', running: 'Выполняется', done: 'Обработка завершена — проверьте результат и охват', failed: 'Завершилось с ошибкой', cancelled: 'Отменено', unavailable: 'Сведения о запуске недоступны'})[status] || 'Состояние не подтверждено';
            },
            visibleMessages(items) {
                return items.filter(m => ['user', 'assistant'].includes(m.role) && typeof m.content === 'string' && m.content.trim());
            },
            async saveChatModel(event) {
                const submitter = event.submitter;
                if (!submitter || this.modelSaving) return;
                if (this.pending || this.attachmentUploading) {
                    this.notice = 'Дождитесь завершения текущей операции перед сменой модели.';
                    return;
                }
                const form = event.currentTarget;
                const body = new FormData(form);
                body.set(submitter.name, submitter.value);
                const picker = submitter.closest('[data-chat-model-picker]');
                this.modelSaving = true;
                this.notice = '';
                try {
                    const response = await fetch(form.action, {
                        method: 'POST',
                        headers: {Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest'},
                        redirect: 'error',
                        body,
                    });
                    const data = await response.json();
                    if (!response.ok && [403, 409, 422].includes(response.status) && data.error) {
                        this.notice = data.error;
                        return;
                    }
                    if (!response.ok || !data.attachment_policy || !Object.hasOwn(data, 'model_id')) {
                        throw new Error('Model preference response not confirmed');
                    }
                    if (this.attachmentPolicy?.model_id !== data.attachment_policy.model_id) {
                        for (const att of this.attachments) att.confirmed = false;
                    }
                    this.attachmentPolicy = data.attachment_policy;
                    this.modelUnsynced = false;
                    const headline = document.querySelector('[data-chat-model]');
                    if (headline && data.label) {
                        const auto = data.model_id === null ? headline.dataset.autoSuffix : '';
                        headline.textContent = headline.dataset.labelPrefix + data.label + auto;
                    }
                    picker?.dispatchEvent(new CustomEvent('model-picker:saved', {detail: data, bubbles: true}));
                } catch (_) {
                    // The response may have been lost after the write; stay safe until a fresh save.
                    this.modelUnsynced = true;
                    this.notice = 'Не удалось подтвердить сохранение модели. Выберите модель ещё раз. Черновик и вложения сохранены.';
                } finally {
                    this.modelSaving = false;
                }
            },
            attachmentModelIssue() {
                const ready = this.readyAttachments();
                if (!this.attachmentPolicy?.image_supported && ready.some(att => att.kind === 'image')) {
                    return 'Модель не поддерживает прикреплённые фото. Выберите модель с поддержкой фото или уберите их из сообщения.';
                }
                const limit = this.attachmentPolicy?.max_turn_attachment_tokens;
                if (limit && ready.reduce((total, att) => total + (Number(att.estimated_tokens) || 0), 0) > limit) {
                    return 'Вложения превышают лимит модели. Выберите модель с большим контекстом или уберите часть файлов.';
                }
                return '';
            },
            attachmentEnabled() {
                return !this.modelSaving && !this.modelUnsynced && Boolean(this.attachmentPolicy?.enabled);
            },
            attachmentAcceptAttr() {
                if (!this.attachmentPolicy) return '';
                const docs = this.attachmentPolicy.allowed_document_extensions || [];
                const imgs = this.attachmentPolicy.allowed_image_extensions || [];
                return [...docs, ...imgs].join(',');
            },
            selectedConnectorRoots() {
                const device = this.connectorSearch.devices.find((item) => String(item.id) === this.connectorDeviceId);
                return device?.roots || [];
            },
            companyReferenceLabel(reference) {
                const parts = [reference.path || 'Файл'];
                if (reference.page) parts.push('стр. ' + reference.page);
                if (reference.sheet) parts.push('лист ' + reference.sheet);
                return parts.join(' · ');
            },
            async searchCompanyReferences() {
                const query = (this.$refs.input?.value || '').trim();
                const selectedRoots = [...this.$root.querySelectorAll('[data-company-root]:checked')].map((input) => input.value);
                if (!query || !this.connectorDeviceId || !selectedRoots.length) {
                    this.connectorSearchError = 'Введите запрос и выберите согласованные папки.';
                    this.connectorReferences = [];
                    return;
                }
                this.connectorSearchPending = true;
                this.connectorSearchError = '';
                this.connectorReferences = [];
                this.connectorSearchPartial = false;
                try {
                    const body = new URLSearchParams({
                        '_csrf': this.csrf,
                        'query': query,
                        'device_id': this.connectorDeviceId,
                    });
                    selectedRoots.forEach((root) => body.append('roots', root));
                    const response = await fetch('/web/chat/connector-search', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json',
                        },
                        body,
                        cache: 'no-store',
                    });
                    const data = await response.json().catch(() => ({}));
                    if (!response.ok || data.error) throw new Error(data.error || 'Поиск подключённых папок недоступен.');
                    this.connectorReferences = Array.isArray(data.references) ? data.references : [];
                    this.connectorSearchPartial = Boolean(data.partial);
                } catch (error) {
                    this.connectorSearchError = error.message || 'Поиск подключённых папок недоступен.';
                } finally {
                    this.connectorSearchPending = false;
                }
            },
            attachmentInfoSeen: false,
            handleAttachClick() {
                const key = window.__chatAttachmentKey;
                if (key && !this.attachmentInfoSeen) {
                    try {
                        this.attachmentInfoSeen = localStorage.getItem(key) === '1';
                    } catch { /* Storage may be disabled in private browsing. */ }
                }
                if (!this.attachmentInfoSeen) {
                    this.$refs.attachmentInfo.showModal();
                    this.attachmentInfoSeen = true;
                    if (key) {
                        try { localStorage.setItem(key, '1'); } catch { /* Keep the page flag. */ }
                    }
                    return;
                }
                if (this.attachmentEnabled()) this.$refs.attachmentInput.click();
                else this.notice = 'Прикрепление файлов пока недоступно.';
            },
            chooseFileFromDialog() {
                this.$refs.attachmentInfo?.close();
                if (this.attachmentEnabled()) {
                    this.$refs.attachmentInput?.click();
                }
            },
            attachmentStateLabel(att) {
                if (!att) return '';
                if (att.state === 'selected') return 'Выбрано — проверка…';
                if (att.state === 'rejected') return 'Отклонено';
                if (att.state === 'processed') return 'Обработано';
                if (att.requires_confirmation) {
                    return att.confirmed ? 'Подтверждено' : 'Требуется подтверждение';
                }
                return 'Готово к отправке';
            },
            readyAttachments() {
                return this.attachments.filter(
                    (a) => a.id && (a.state === 'uploaded' || a.state === 'confirm_required')
                );
            },
            hasRejectedAttachments() {
                return this.attachments.some((a) => a.state === 'rejected');
            },
            hasUnconfirmedLargeAttachments() {
                const ready = this.readyAttachments();
                if (!ready.length) return false;
                if (ready.some((a) => a.requires_confirmation && !a.confirmed)) return true;
                const policy = this.attachmentPolicy;
                const ratio = policy?.limits?.confirm_model_ratio;
                const modelThreshold = ratio && policy?.model_max_tokens ? Math.ceil(ratio * policy.model_max_tokens) : Infinity;
                const threshold = Math.min(policy?.confirm_token_threshold || 1500, modelThreshold);
                const totalTokens = ready.reduce((acc, a) => acc + (Number(a.estimated_tokens) || 0), 0);
                return totalTokens >= threshold && !ready.every((a) => a.confirmed);
            },
            toggleAttachmentConfirm(clientId, checked) {
                const item = this.attachments.find((a) => a.clientId === clientId);
                if (item) {
                    item.confirmed = Boolean(checked);
                }
            },
            async onFilesSelected(event) {
                const inputEl = event?.target;
                const files = Array.from(inputEl?.files || []);
                // Reset immediately so selecting the same file again triggers change in Safari/Chrome
                if (inputEl) inputEl.value = '';
                if (!files.length || !this.attachmentEnabled()) return;

                const maxFiles = this.attachmentPolicy?.max_files_per_turn || 4;
                const activeCount = this.attachments.filter((a) => a.state !== 'rejected').length;
                if (activeCount + files.length > maxFiles) {
                    this.notice = `Можно прикрепить не более ${maxFiles} файлов к одному сообщению.`;
                    return;
                }
                this.notice = '';
                for (const file of files) {
                    await this.uploadAttachment(file);
                }
            },
            async uploadAttachment(file) {
                const clientId = 'att-' + (++this.attachmentSeq) + '-' + Date.now();
                this.attachments.push({
                    clientId,
                    id: null,
                    filename: file.name || 'file',
                    size_bytes: file.size || 0,
                    state: 'selected',
                    summary_label: 'Проверка формата и оценка токенов…',
                    estimated_tokens: 0,
                    estimated_cost_usd: 0,
                    requires_confirmation: false,
                    confirmation_reason: '',
                    omitted_note: '',
                    confirmed: false,
                    error: '',
                });
                const entry = this.attachments[this.attachments.length - 1];
                this.attachmentUploading = true;
                try {
                    const formData = new FormData();
                    formData.append('_csrf', this.csrf);
                    formData.append('file', file);
                    if (this.workspaceTaskId) {
                        formData.append('task_id', String(this.workspaceTaskId));
                    }
                    const response = await fetch('/web/chat/attachments', {
                        method: 'POST',
                        headers: {
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json',
                        },
                        body: formData,
                    });
                    let data = {};
                    try {
                        data = await response.json();
                    } catch (_) {
                        data = {};
                    }
                    if (!response.ok || data.error || !data.attachment) {
                        entry.state = 'rejected';
                        entry.summary_label = '';
                        entry.error = data.error || `Файл отклонён (${response.status}).`;
                        return;
                    }
                    const srv = data.attachment;
                    entry.id = srv.id;
                    entry.kind = srv.kind;
                    entry.filename = srv.filename || entry.filename;
                    entry.summary_label = srv.summary_label || '';
                    entry.estimated_tokens = Number(srv.estimated_tokens) || 0;
                    entry.estimated_cost_usd = Number(srv.estimated_cost_usd) || 0;
                    entry.requires_confirmation = Boolean(srv.requires_confirmation);
                    entry.confirmation_reason = srv.confirmation_reason || '';
                    entry.omitted_note = srv.omitted_note || '';
                    entry.state = entry.requires_confirmation ? 'confirm_required' : 'uploaded';
                } catch (err) {
                    console.error('Attachment upload error:', err);
                    entry.state = 'rejected';
                    entry.summary_label = '';
                    entry.error = err.message || 'Не удалось загрузить файл.';
                } finally {
                    this.attachmentUploading = this.attachments.some((a) => a.state === 'selected');
                }
            },
            async removeAttachment(clientId) {
                const idx = this.attachments.findIndex((a) => a.clientId === clientId);
                if (idx === -1) return;
                const [removed] = this.attachments.splice(idx, 1);
                if (removed?.id) {
                    try {
                        await fetch(`/chat/attachments/${encodeURIComponent(removed.id)}/delete`, {
                            method: 'POST',
                            headers: {
                                'Content-Type': 'application/x-www-form-urlencoded',
                                'X-Requested-With': 'XMLHttpRequest',
                                'Accept': 'application/json',
                            },
                            body: new URLSearchParams({ '_csrf': this.csrf }),
                        });
                    } catch (_) {
                        // Best-effort server cleanup
                    }
                }
            },
            async cleanupStagedAttachments() {
                const staged = this.attachments.filter((a) => a.id);
                this.attachments = [];
                if (!staged.length) return;
                try {
                    await fetch('/web/chat/attachments/cleanup', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json',
                        },
                        body: new URLSearchParams({ '_csrf': this.csrf }),
                    });
                } catch (_) {
                    // Best-effort cleanup
                }
            },
            // Shared ui-confirm dialog (see docs/product/UI_STYLE_GUIDE.md §6);
            // fails closed when the dialog script is unavailable.
            async confirmViaDialog({ title, message, label }) {
                const ask = globalThis.uiConfirm;
                return typeof ask === 'function' ? ask({ title, message, label }) : false;
            },
            async requestConfirmation(kind, id = null) {
                if (this.pending || this.conversationLoading || this.conversation?.available === false) return;
                const conversation = this.conversationParam();
                const generation = this.conversationRequest;
                const texts = {
                    clear: {
                        title: 'Очистить историю диалога?',
                        message: 'Вся история этого диалога будет удалена без восстановления.',
                        label: 'Очистить',
                    },
                    delete: {
                        title: 'Удалить сообщение?',
                        message: 'Сообщение будет удалено без восстановления.',
                        label: 'Удалить',
                    },
                }[kind];
                if (!texts) return;
                if (typeof globalThis.uiConfirm !== 'function') {
                    this.notice = 'Не удалось открыть подтверждение. Обновите страницу и повторите попытку.';
                    return;
                }
                if (await this.confirmViaDialog(texts) !== true) return;
                if (generation !== this.conversationRequest || conversation !== this.conversationParam()
                    || this.pending || this.conversationLoading || this.conversation?.available === false) return;
                if (kind === 'clear') return this.clearHistory();
                if (kind === 'delete' && Number.isSafeInteger(id) && this.messages.some(m => m.id === id)) {
                    return this.deleteMessage(id);
                }
            },
            isLast(message) { return this.messages.at(-1)?.id === message.id },
            thinkingLabel() {
                if (this.thinkingSeconds >= 20) return 'Почти готово…'
                if (this.thinkingSeconds >= 6) return 'Работаю с данными…'
                return 'Думаю…'
            },
            startThinking() {
                this.stopThinking()
                this.thinkingSeconds = 0
                this.thinkingTimer = setInterval(() => { this.thinkingSeconds++ }, 1000)
            },
            stopThinking() {
                if (this.thinkingTimer) clearInterval(this.thinkingTimer)
                this.thinkingTimer = null
            },
            resizeInput() { const el = this.$refs.input; el.style.height = 'auto'; el.style.height = Math.min(el.scrollHeight, 180) + 'px'; },
            stopGeneration() {
                if (this.abortController) this.abortController.abort();
                if (this.attachments.some((a) => a.id)) {
                    this.cleanupStagedAttachments();
                }
            },
            safeMarkdown(html) {
                const doc = new DOMParser().parseFromString(html, 'text/html');
                const allowed = new Set(['P','BR','STRONG','EM','DEL','UL','OL','LI','H1','H2','H3','H4','BLOCKQUOTE','PRE','CODE','A','TABLE','THEAD','TBODY','TR','TH','TD','HR','DIV','SPAN','BUTTON']);
                for (const el of Array.from(doc.body.querySelectorAll('*')).reverse()) {
                    if (!allowed.has(el.tagName)) { el.replaceWith(doc.createTextNode(el.textContent || '')); continue; }
                    for (const attr of Array.from(el.attributes)) {
                        const safe = (attr.name === 'href' && el.tagName === 'A' && /^(https?:|mailto:|\/(?!\/)|#)/i.test(attr.value.trim())) || (attr.name === 'data-copy-json' && el.tagName === 'BUTTON') || (attr.name === 'type' && el.tagName === 'BUTTON') || (attr.name === 'class' && /^(json-|whitespace-pre-wrap|break-all|text-xs|text-cyan-200)/.test(attr.value));
                        if (!safe) el.removeAttribute(attr.name);
                    }
                    if (el.tagName === 'BUTTON') el.setAttribute('type','button');
                }
                return doc.body.innerHTML;
            },

            renderMarkdown(text) {
                if (!text) return ""

                // Extract ```json ... ``` blocks and standalone JSON, replace with placeholders
                const jsonBlocks = []
                let id = 0

                // 1) ```json blocks
                text = text.replace(/```json\s*([\s\S]*?)```/g, (match, code) => {
                    const idx = id++
                    jsonBlocks.push({ type: 'fenced', code: code })
                    return `%%JSON_BLOCK_${idx}%%`
                })

                // 2) Standalone JSON (entire message is one object/array)
                const stripped = text.trim()
                if ((stripped.startsWith("{") || stripped.startsWith("[")) && !stripped.startsWith("<")) {
                    try {
                        JSON.parse(stripped)
                        const idx = id++
                        jsonBlocks.push({ type: 'standalone', code: stripped })
                        text = `%%JSON_BLOCK_${idx}%%`
                    } catch (e) {
                        // Not valid JSON, fall through to markdown
                    }
                }

                let html
                try {
                    html = marked.parse(text)
                } catch (e) {
                    html = text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/\n/g, "<br>")
                }

                // Restore JSON blocks — use data-* + event delegation to avoid escaping hell
                html = html.replace(/%%JSON_BLOCK_(\d+)%%/g, (match, num) => {
                    const block = jsonBlocks[parseInt(num)]
                    if (!block) return match
                    const display = block.code
                        .replace(/&/g, '&amp;')
                        .replace(/</g, '&lt;')
                        .replace(/>/g, '&gt;')
                    const attrSafe = block.code
                        .replace(/&/g, '&amp;')
                        .replace(/"/g, '&quot;')
                        .replace(/</g, '&lt;')
                        .replace(/>/g, '&gt;')
                    return (
                        '<div class="json-block">' +
                        '<div class="json-block-header">' +
                        '<span class="json-block-label">JSON</span>' +
                        '<button type="button" class="json-copy-btn" data-copy-json="' + attrSafe + '">Копировать</button>' +
                        '</div>' +
                        '<pre class="whitespace-pre-wrap break-all text-xs text-cyan-200">' +
                        display +
                        '</pre></div>'
                    )
                })

                return this.safeMarkdown(html)
            },

            conversationParam() {
                return this.conversation?.value || 'main';
            },

            isGeneralChat() {
                return !this.isEmbedded && this.conversationParam() === 'main';
            },

            conversationBlocked() {
                // Only an unavailable conversation is blocked. A task without a
                // scenario still has a conversation; delegation of execution is
                // a separate gate the server enforces on the run, not on talk.
                return this.conversation?.available === false
            },

            draftKey() {
                return 'chat.draft:' + this.conversationParam();
            },

            stashDraft() {
                const textarea = this.$refs.input;
                if (!textarea) return;
                try {
                    const text = textarea.value || '';
                    if (text) sessionStorage.setItem(this.draftKey(), text);
                    else sessionStorage.removeItem(this.draftKey());
                } catch (_) { /* Drafts are a convenience, not a guarantee. */ }
            },

            restoreDraft() {
                const textarea = this.$refs.input;
                if (!textarea) return;
                let text = '';
                try { text = sessionStorage.getItem(this.draftKey()) || ''; } catch (_) { /* no storage */ }
                textarea.value = text;
                this.resizeInput();
            },

            async selectConversation(value) {
                const next = value || 'main';
                if (next === this.conversationParam()) return;
                // A turn or a pending confirmation belongs to its own session.
                // Switching detaches from the turn: its late answer is dropped
                // below, and the confirmation is still there on the way back.
                if (this.pending) {
                    this.sendToken += 1;
                    this.pending = false;
                    this.sending = false;
                    this.stopThinking();
                }
                const token = ++this.conversationRequest;
                // The old transcript must leave the view at once: showing it under
                // the new title would attribute one conversation's messages to
                // another while the fetch is in flight.
                const previous = {
                    conversation: this.conversation,
                    messages: this.messages,
                    awaitingConfirmation: this.awaitingConfirmation,
                };
                this.stashDraft();
                this.conversationLoading = true;
                this.messages = [];
                this.awaitingConfirmation = false;
                this.savedTask = null;
                const url = next === 'main' ? '/web/chat' : '/web/chat?conversation=' + encodeURIComponent(next);
                try {
                    const response = await fetch(url, {
                        headers: {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'},
                        cache: 'no-store',
                    })
                    let data = {}
                    try { data = await response.json() } catch (parseError) { if (response.ok) throw parseError }
                    // A late answer for an older selection must not overwrite the
                    // transcript the user is looking at now.
                    if (token !== this.conversationRequest) return;
                    if (!response.ok || !data.conversation) {
                        // A denied selection has no composer target; the previous
                        // view comes back instead of an empty page.
                        this.conversation = previous.conversation;
                        this.messages = previous.messages;
                        this.awaitingConfirmation = previous.awaitingConfirmation;
                        this.notice = data.error || 'Разговор недоступен.'
                        return
                    }
                    this.conversation = data.conversation;
                    this.conversationTabs = data.conversation_tabs || this.conversationTabs;
                    this.savedCursor = data.saved_cursor || null;
                    this.older = data.older || null;
                    this.messages = this.visibleMessages(data.messages || []);
                    this.awaitingConfirmation = Boolean(data.awaiting_confirmation);
                    this.attachments = [];
                    this.savedTask = null;
                    if (window.parent !== window) {
                        window.parent.postMessage({ type: 'task-chat-clear-saved' }, window.location.origin);
                    }
                    this.notice = data.conversation.available === false ? (data.conversation.reason || 'Разговор недоступен.') : '';
                    window.history.replaceState({}, '', url);
                    this.restoreDraft();
                    this.$nextTick(() => { this.scrollToBottom(); this.onScroll(); });
                } catch (err) {
                    if (token !== this.conversationRequest) return;
                    console.error('Conversation switch error:', err)
                    this.conversation = previous.conversation;
                    this.messages = previous.messages;
                    this.awaitingConfirmation = previous.awaitingConfirmation;
                    this.notice = 'Не удалось открыть разговор.'
                } finally {
                    if (token === this.conversationRequest) this.conversationLoading = false;
                }
            },

            async loadOlder(kind) {
                if (this.paging || this.pending || this.conversationLoading) return;
                const tasks = kind === 'tasks';
                const cursor = tasks ? this.savedCursor : this.older;
                if (!cursor?.token) return;
                const generation = this.conversationRequest;
                const current = () => generation === this.conversationRequest && !this.pending &&
                    cursor.token === (tasks ? this.savedCursor?.token : this.older?.token);
                this.paging = true;
                try {
                    const params = new URLSearchParams({kind, conversation: this.conversationParam(), ...cursor});
                    const response = await fetch('/web/chat/older?' + params, {cache: 'no-store', headers: {Accept:'application/json'}});
                    if (!response.ok) throw new Error();
                    const data = await response.json();
                    if (!current()) return;
                    if (tasks) {
                        this.savedCursor = data.saved_cursor;
                        const seen = new Set(this.conversationTabs.map(tab => tab.value));
                        this.conversationTabs.push(...data.conversation_tabs.filter(tab => !seen.has(tab.value)));
                        return;
                    }
                    const el = this.scrollContainer();
                    const offset = el.scrollHeight - el.scrollTop;
                    const seen = new Set(this.messages.map(msg => msg.id));
                    this.older = data.older;
                    this.messages = [...this.visibleMessages(data.messages).filter(msg => !seen.has(msg.id)), ...this.messages];
                    this.$nextTick(() => {
                        if (generation === this.conversationRequest) el.scrollTop = el.scrollHeight - offset;
                    });
                } catch {
                    if (current()) this.notice = 'Не удалось загрузить историю. Повторите попытку.';
                } finally {
                    this.paging = false;
                }
            },

            async loadTranscript() {
                const generation = this.conversationRequest;
                const response = await fetch('/web/chat?conversation=' + encodeURIComponent(this.conversationParam()), {
                    headers: {
                        'X-Requested-With': 'XMLHttpRequest',
                        'Accept': 'application/json, text/plain, */*',
                    },
                })
                const data = await response.json()
                if (generation !== this.conversationRequest) return;
                if (!response.ok) throw new Error(data.error || 'Не удалось обновить диалог')
                this.older = data.older || null;
                    this.messages = this.visibleMessages(data.messages || [])
                this.awaitingConfirmation = Boolean(data.awaiting_confirmation);
                this.$nextTick(() => this.scrollToBottom())
            },

            async sendMessage(preset = '', forceConfirmLarge = false) {
                const textarea = this.$refs.input
                const rawText = (typeof preset === 'string' && preset ? preset : textarea.value).trim()
                const readyAtts = this.readyAttachments()
                if (this.isLocalOnlyBlocked()) {
                    this.notice = 'Этот контекст нельзя передавать в облачный чат. Локальный маршрут не настроен.'
                    return
                }
                if (this.conversationBlocked()) {
                    this.notice = this.conversation?.reason === 'task_closed'
                        ? 'Задача закрыта: история сохранена, новые поручения недоступны.'
                        : 'В этом разговоре отправка недоступна: выберите другой разговор.'
                    return
                }
                if (this.modelSaving || this.modelUnsynced) return
                const attachmentIssue = this.attachmentModelIssue()
                if (attachmentIssue) {
                    this.notice = attachmentIssue
                    return
                }
                if ((!rawText && !readyAtts.length) || this.pending || this.workspaceContextBlocked()) return
                if (this.attachmentUploading) {
                    this.notice = 'Дождитесь завершения проверки и загрузки вложений.'
                    return
                }
                if (this.hasRejectedAttachments()) {
                    this.notice = 'Удалите отклонённые вложения перед отправкой сообщения.'
                    return
                }
                if (!forceConfirmLarge && this.hasUnconfirmedLargeAttachments()) {
                    const totalTokens = readyAtts.reduce((acc, a) => acc + (Number(a.estimated_tokens) || 0), 0)
                    const modelMax = this.attachmentPolicy?.model_max_tokens || 4096
                    const confirmed = await this.confirmViaDialog({
                        title: 'Подтвердить отправку вложений?',
                        message: `Крупное вложение (~${totalTokens} токенов при лимите модели ${modelMax}). Подтвердить отправку и расход токенов?`,
                        label: 'Отправить',
                    })
                    if (!confirmed) return
                    for (const att of this.readyAttachments()) {
                        att.confirmed = true;
                    }
                    return this.sendMessage(typeof preset === 'string' ? preset : '', true);
                }

                const text = rawText || 'Проанализируй прикреплённые файлы в контексте задачи.'
                const attachmentIds = readyAtts.map((a) => a.id).join(',')
                const confirmLarge = (forceConfirmLarge || readyAtts.some((a) => a.confirmed)) ? '1' : ''

                this.notice = ''
                this.draftNotice = '';
                const selectedId = this.workspaceTaskId;
                const activeContext = this.evidenceContext;
                const sendToken = ++this.sendToken;
                const stillCurrent = () => sendToken === this.sendToken;

                this.pending = true
                this.sending = true
                this.abortController = new AbortController()
                this.startThinking()

                // Optimistic: show user message immediately
                const optimisticText = readyAtts.length
                    ? `[Вложения: ${readyAtts.map((a) => a.filename).join(', ')}]

${text}`
                    : text
                const userMsg = {
                    id: 'pending-' + Date.now(),
                    role: 'user',
                    content: optimisticText,
                    created_at: new Date().toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' }),
                }
                this.messages.push(userMsg)
                textarea.value = ''
                textarea.style.height = 'auto'
                this.$nextTick(() => this.scrollToBottom())

                try {
                    const response = await fetch('/web/chat', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json, text/plain, */*',
                        },
                        body: new URLSearchParams({
                            '_csrf': this.csrf,
                            'text': text,
                            'conversation': this.conversationParam(),
                            ...(selectedId ? {task_id: selectedId} : {}),
                            ...(activeContext ? {context_type: activeContext.type, context_id: activeContext.context_id, boundary: activeContext.boundary} : {}),
                            ...(attachmentIds ? {attachment_ids: attachmentIds} : {}),
                            ...(confirmLarge ? {confirm_large: confirmLarge} : {}),
                        }),
                        signal: this.abortController.signal,
                    })

                    let data = {}
                    try {
                        data = await response.json()
                    } catch (parseError) {
                        // A gateway/HTML error page is still an error with a
                        // status code, not "the server said nothing".
                        if (response.ok) throw parseError
                    }
                    // The reader moved to another conversation: this turn's
                    // transcript and notices belong to the old one.
                    if (!stillCurrent()) return

                    if (!response.ok || data.error) {
                        const error = new Error(data.error || `Ошибка отправки (${response.status})`)
                        error.code = data.code || null
                        throw error
                    }

                    for (const att of readyAtts) {
                        att.state = 'processed'
                    }
                    this.attachments = []

                    // Replace with full transcript from server (includes user msg + assistant replies)
                    this.older = data.older || null;
                    this.messages = this.visibleMessages(data.messages || [])
                    if (data.conversation) this.conversation = data.conversation
                    if (data.conversation_tabs) {
                        this.conversationTabs = data.conversation_tabs;
                        this.savedCursor = data.saved_cursor || null;
                    }
                    this.awaitingConfirmation = Boolean(data.awaiting_confirmation);
                    this.savedTask = data.saved_task || null;
                    if (window.parent !== window && this.conversation?.kind === 'task') {
                        window.parent.postMessage(
                            { type: 'task-chat-turn', conversation: this.conversationParam() },
                            window.location.origin,
                        );
                        // This answer replaces the previous one: a stale offer
                        // must not survive a later read or failed write.
                        window.parent.postMessage(
                            { type: 'task-chat-clear-saved' },
                            window.location.origin,
                        );
                        if (this.savedTask) {
                            // The drawer owns the dialog: it offers the return to
                            // the task card and closes itself on acceptance.
                            window.parent.postMessage(
                                { type: 'task-chat-saved', ...this.savedTask },
                                window.location.origin,
                            );
                        }
                    }
                    if (data.warning) this.notice = data.warning
                    else if (data.awaiting_confirmation) {
                        // A staged confirmation is a question, not a missing
                        // answer: the server keeps it in the transcript now, so
                        // the "no text" notice must not contradict it.
                        this.notice = ''
                    }
                    else if (this.messages.at(-1)?.role !== 'assistant') this.notice = 'Ответ без текста. Проверьте результат действия или уточните запрос.'
                    this.$nextTick(() => this.scrollToBottom())
                } catch (err) {
                    if (!stillCurrent()) return
                    if (err.name === 'AbortError') {
                        this.notice = 'Генерация остановлена.'
                        this.loadTranscript().catch(() => { })
                        return
                    }
                    console.error('Chat send error:', err)
                    // Keep the user's message visible and mark it as not sent:
                    // removing it made a refused turn look like the text was
                    // never typed, which is exactly how a spent daily limit
                    // looked like a broken form.
                    userMsg.failed = true
                    textarea.value = rawText
                    this.notice = (err.code === 'daily_limit_reached' ? 'Лимит: ' : '') +
                        (err.message || 'Не удалось отправить сообщение.')
                    this.$nextTick(() => this.scrollToBottom())
                } finally {
                    if (stillCurrent()) {
                        this.pending = false
                        this.sending = false
                        this.abortController = null
                        this.stopThinking()
                    }
                    if (this.workspaceTaskId) this.refreshWorkspaceTask();
                }
            },

            async clearHistory() {
                if (this.pending) return
                this.pending = true
                try {
                    const response = await fetch('/web/chat', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json, text/plain, */*',
                        },
                        body: new URLSearchParams({
                            '_csrf': this.csrf,
                            'text': '/stop',
                            'conversation': this.conversationParam(),
                        }),
                    })
                    const data = await response.json()
                    if (!response.ok || data.error) throw new Error(data.error)
                    this.older = data.older || null;
                    this.messages = this.visibleMessages(data.messages || [])
                    this.awaitingConfirmation = Boolean(data.awaiting_confirmation);
                    this.attachments = [];
                    this.pending = false;
                    if (this.conversation.kind !== 'task') this.clearWorkspaceTask();
                    if (data.warning) this.notice = data.warning
                    this.$nextTick(() => this.scrollToBottom())
                } catch (err) {
                    console.error('Clear history error:', err)
                    this.notice = 'Не удалось очистить историю: ' + (err.message || '')
                } finally {
                    this.pending = false
                }
            },

            async deleteMessage(messageId) {
                if (this.pending) return
                this.pending = true
                try {
                    const response = await fetch(`/chat/message/${messageId}/delete`, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Requested-With': 'XMLHttpRequest',
                            'Accept': 'application/json, text/plain, */*',
                        },
                        body: new URLSearchParams({
                            '_csrf': this.csrf,
                            'conversation': this.conversationParam(),
                        }),
                    })
                    const data = await response.json()
                    if (!response.ok || data.error) throw new Error(data.error)
                    // Reload transcript
                    await this.loadTranscript()
                } catch (err) {
                    console.error('Delete message error:', err)
                    this.notice = 'Не удалось удалить сообщение: ' + (err.message || '')
                } finally { this.pending = false }
            },

            scrollContainer() {
                // The whole page scrolls now: .shell-content is the scroller,
                // window/document is the fallback.
                if (this.isEmbedded && this.$refs.messages) return this.$refs.messages;
                return document.querySelector('.shell-content') || document.scrollingElement || document.documentElement;
            },

            scrollToBottom() {
                const scroller = this.scrollContainer();
                // The embedded composer is outside the scrolling transcript. Calling
                // scrollIntoView on it would move the entire task page instead.
                if (this.isEmbedded && this.$refs.messages) {
                    this.$refs.messages.scrollTop = this.$refs.messages.scrollHeight;
                    return;
                }
                const target = this.$refs.form || this.$refs.end;
                if (target && target.scrollIntoView) {
                    target.scrollIntoView({ behavior: "smooth", block: "end" });
                    return;
                }
                if (scroller) {
                    const top = scroller === document.scrollingElement || scroller === document.documentElement
                        ? document.documentElement.scrollHeight
                        : scroller.scrollHeight;
                    scroller.scrollTo({ top, behavior: "smooth" });
                }
            },

            onScroll() {
                const scroller = this._scroller || this.scrollContainer();
                const form = this.$refs.form;
                if (!scroller || !form) return;
                const isDoc = scroller === document.scrollingElement || scroller === document.documentElement;
                const bounds = isDoc ? {top: 0, bottom: window.innerHeight} : scroller.getBoundingClientRect();
                const rect = form.getBoundingClientRect();
                // Only offer the shortcut after the entire composer is below view.
                // A tall context panel must not make it appear beside a visible input.
                this.autoScroll = rect.top < bounds.bottom + 80;
                const chat = this.$refs.messages?.getBoundingClientRect();
                if (chat && this.$refs.scrollButton) {
                    this.$refs.scrollButton.style.left = (chat.left + chat.width / 2) + 'px';
                    // The embedded transcript scrolls independently. Its shortcut
                    // must sit over the transcript, not cover the model trigger.
                    if (this.isEmbedded) {
                        this.$refs.scrollButton.style.bottom = Math.max(16, window.innerHeight - chat.bottom + 12) + 'px';
                    }
                }
            },

            copyText(text, event) {
                navigator.clipboard.writeText(text).then(() => {
                    // Brief visual feedback
                    const btn = event.target.closest("button")
                    if (btn) {
                        const orig = btn.innerHTML
                        btn.innerHTML = "<svg xmlns=\"http://www.w3.org/2000/svg\" class=\"h-3.5 w-3.5 text-emerald-400\" fill=\"none\" viewBox=\"0 0 24 24\" stroke-width=\"2\" stroke=\"currentColor\"><path stroke-linecap=\"round\" stroke-linejoin=\"round\" d=\"m4.5 12.75 6 6 9-13.5\"/></svg>"
                        setTimeout(() => {
                            btn.innerHTML = orig
                        }, 1500)
                    }
                }).catch(() => { this.notice = 'Не удалось скопировать. Выделите текст сообщения вручную.' })
            },
        }
    }
