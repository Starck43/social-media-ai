(() => {
    const selector = '[data-chat-model-picker]';
    // Leave room for both columns and the popover's horizontal padding and borders.
    const NARROW_BREAKPOINT = 478;
    const AIM_DELAY_MS = 220;
    const AIM_HISTORY_MS = 350;
    const AIM_MARGIN_PX = 24;
    const coarseMedia = typeof window.matchMedia === 'function'
        ? window.matchMedia('(hover: none), (pointer: coarse)')
        : { matches: false };
    const states = new WeakMap();

    const rows = picker => [...picker.querySelectorAll('[data-chat-model-option]')];
    const hasDetail = picker => Boolean(picker.querySelector('[data-chat-model-detail]'));
    const hasCredits = picker => Boolean(picker.querySelector('.chat-model-credits'));
    const needsLayoutSync = picker => hasDetail(picker) || hasCredits(picker);

    function stateOf(picker) {
        let state = states.get(picker);
        if (!state) {
            state = { history: [], aimTimer: null, pendingId: null };
            states.set(picker, state);
        }
        return state;
    }

    function clearAimTimer(picker) {
        const state = stateOf(picker);
        if (state.aimTimer !== null) {
            clearTimeout(state.aimTimer);
            state.aimTimer = null;
        }
        state.pendingId = null;
    }

    function layoutHost(picker) {
        return picker.closest('.chat-composer-bar, .chat-composer, .chat-page') || picker.parentElement;
    }

    function isNarrow(picker) {
        return (layoutHost(picker)?.clientWidth || window.innerWidth) <= NARROW_BREAKPOINT;
    }

    function shouldUseStepped(picker) {
        if (!hasDetail(picker)) return false;
        return picker.dataset.inputMode === 'touch' || coarseMedia.matches || isNarrow(picker);
    }

    function syncLayout(picker, { resetStep = false } = {}) {
        if (!picker || !hasDetail(picker)) return;
        if (shouldUseStepped(picker)) {
            picker.dataset.pickerLayout = 'stepped';
            if (resetStep || !picker.dataset.step) {
                const detail = picker.querySelector('[data-chat-model-detail]');
                picker.dataset.step = !resetStep && detail.contains(document.activeElement) ? 'detail' : 'list';
            }
        } else {
            const backFocused = document.activeElement === picker.querySelector('[data-chat-model-back]');
            picker.dataset.pickerLayout = 'split';
            delete picker.dataset.step;
            if (backFocused) focusList(picker);
        }
    }

    function focusList(picker) {
        const activeId = picker.dataset.activePreview ?? picker.dataset.preview ?? '';
        const target = rows(picker).find(el => el.dataset.id === activeId && !el.parentElement.hidden)
            || picker.querySelector('input[type=search]');
        target?.focus();
    }

    function setStep(picker, step, { focus = true } = {}) {
        if (!picker || !hasDetail(picker)) return;
        picker.dataset.pickerLayout = 'stepped';
        picker.dataset.step = step;
        if (!focus) return;
        if (step === 'detail') {
            const target = picker.querySelector('[data-detail]:not([hidden]) button[aria-pressed=true]')
                || picker.querySelector('[data-chat-model-back]');
            target?.focus();
        } else {
            focusList(picker);
        }
    }

    function parseJsonDataset(raw) {
        if (!raw) return {};
        try {
            return JSON.parse(raw);
        } catch (_) {
            return {};
        }
    }

    function providerTokensText(count) {
        return count == null
            ? 'Нет данных о расходе от провайдера.'
            : 'Провайдер подтвердил токенов за 30 дней в этом пространстве: ' + count + '.';
    }

    function creditRateFor(picker, row, rates) {
        const chat = picker.classList.contains('picker-chat');
        const chosen = row?.classList.contains('is-current');
        const effort = chat && !chosen ? row.value.split(':')[1] : picker.dataset.creditEffort;
        return rates[effort || 'none'];
    }

    function renderCreditsRow(picker, row, { updateTrigger = true, rates = null, usage = null } = {}) {
        const label = picker.querySelector('[data-credit-label]');
        if (!label) return;
        const source = row?.dataset.source;
        const plan = picker.querySelector('[data-credit-plan]');
        const personal = picker.querySelector('[data-credit-personal]');
        plan.hidden = personal.hidden = true;
        const chosen = row?.classList.contains('is-current');
        const trigger = updateTrigger ? picker.querySelector('[data-credit-trigger]') : null;
        if (chosen && trigger) trigger.textContent = '';
        if (!row || row.hasAttribute('data-inactive')) {
            label.textContent = 'Модель недоступна';
        } else if (source === 'auto') {
            label.textContent = 'Автовыбор · расход зависит от выбранной модели';
        } else if (source === 'personal') {
            label.textContent = 'Личный ключ';
            if (chosen && trigger) trigger.textContent = 'Свой ключ';
            const usageMap = usage || parseJsonDataset(picker.dataset.providerUsage);
            personal.querySelector('[data-provider-tokens]').textContent = providerTokensText(usageMap[row.dataset.id]);
            personal.hidden = false;
        } else if (source === 'platform' || source === 'plan') {
            const rateMap = rates || parseJsonDataset(picker.dataset.creditRates);
            const rate = creditRateFor(picker, row, rateMap);
            label.textContent = 'ИИ-кредиты · ' + (Number.isInteger(rate) ? '×' + rate : 'множитель неизвестен');
            if (chosen && trigger && Number.isInteger(rate)) trigger.textContent = '×' + rate;
            plan.hidden = false;
        } else {
            label.textContent = 'Данные об оплате недоступны';
        }
    }

    function showCredits(picker, id) {
        if (!picker.querySelector('[data-credit-label]')) return;
        const row = rows(picker).find(item => item.dataset.id === id);
        renderCreditsRow(picker, row, { updateTrigger: true });
    }

    function syncCreditsHeight(picker) {
        const credits = picker?.querySelector('.chat-model-credits');
        if (!credits) return;
        if (!picker.open) {
            credits.style.removeProperty('min-height');
            return;
        }
        const label = credits.querySelector('[data-credit-label]');
        const plan = credits.querySelector('[data-credit-plan]');
        const personal = credits.querySelector('[data-credit-personal]');
        if (!label || !plan || !personal) return;

        // Lock the footer to the tallest credit/key state among available models so
        // upward-opening popovers never shift under the pointer during hover/focus preview.
        const rates = parseJsonDataset(picker.dataset.creditRates);
        const usage = parseJsonDataset(picker.dataset.providerUsage);
        const candidates = [];
        const seen = new Set();
        let longestPersonal = null;
        let longestPersonalLen = -1;
        let longestPlan = null;
        let longestPlanLen = -1;

        for (const row of rows(picker)) {
            const kind = row.hasAttribute('data-inactive') ? 'inactive' : (row.dataset.source || 'unknown');
            if (kind === 'personal') {
                const len = providerTokensText(usage[row.dataset.id]).length;
                if (len > longestPersonalLen) {
                    longestPersonalLen = len;
                    longestPersonal = row;
                }
            } else if (kind === 'platform' || kind === 'plan') {
                const rate = creditRateFor(picker, row, rates);
                const len = ('ИИ-кредиты · ' + (Number.isInteger(rate) ? '×' + rate : 'множитель неизвестен')).length;
                if (len > longestPlanLen) {
                    longestPlanLen = len;
                    longestPlan = row;
                }
            } else if (!seen.has(kind)) {
                seen.add(kind);
                candidates.push(row);
            }
        }
        if (longestPersonal) candidates.push(longestPersonal);
        if (longestPlan) candidates.push(longestPlan);
        if (!candidates.length) return;

        const prevLive = credits.getAttribute('aria-live');
        const prevLabel = label.textContent;
        const prevPlanHidden = plan.hidden;
        const prevPersonalHidden = personal.hidden;
        const tokensEl = personal.querySelector('[data-provider-tokens]');
        const prevTokens = tokensEl ? tokensEl.textContent : '';

        let maxHeight = 0;
        credits.setAttribute('aria-live', 'off');
        credits.style.minHeight = '0px';
        try {
            for (const row of candidates) {
                renderCreditsRow(picker, row, { updateTrigger: false, rates, usage });
                maxHeight = Math.max(maxHeight, credits.getBoundingClientRect().height);
            }
        } finally {
            label.textContent = prevLabel;
            plan.hidden = prevPlanHidden;
            personal.hidden = prevPersonalHidden;
            if (tokensEl) tokensEl.textContent = prevTokens;
            if (maxHeight > 0) credits.style.minHeight = Math.ceil(maxHeight) + 'px';
            else credits.style.removeProperty('min-height');
            if (prevLive === null) credits.removeAttribute('aria-live');
            else credits.setAttribute('aria-live', prevLive);
        }
    }

    document.addEventListener('model-picker:effort', event => {
        const picker = event.target.matches(selector) ? event.target : event.target.querySelector(selector);
        if (!picker) return;
        picker.dataset.creditEffort = event.detail;
        showCredits(picker, picker.querySelector('.is-current')?.dataset.id);
        if (picker.open) syncCreditsHeight(picker);
    });

    function preview(picker, id) {
        const targetId = id ?? '';
        picker.dataset.activePreview = targetId;
        showCredits(picker, targetId);
        for (const section of picker.querySelectorAll('[data-detail]')) {
            section.hidden = section.dataset.detail !== targetId;
        }
        for (const row of rows(picker)) {
            row.classList.toggle('is-previewing', row.dataset.id === targetId);
        }
    }

    function recordPointer(picker, x, y) {
        const state = stateOf(picker);
        const now = Date.now();
        state.history.push({ x, y, t: now });
        while (state.history.length > 8 || (state.history.length > 2 && now - state.history[0].t > AIM_HISTORY_MS)) {
            state.history.shift();
        }
    }

    function aimsIntoTriangle(origin, curr, rect) {
        if (!origin || curr.x <= origin.x + 1 || origin.x >= rect.left) return false;
        const dxToDetail = rect.left - origin.x;
        if (dxToDetail <= 0) return false;
        const slopeTop = (rect.top - AIM_MARGIN_PX - origin.y) / dxToDetail;
        const slopeBottom = (rect.bottom + AIM_MARGIN_PX - origin.y) / dxToDetail;
        const slopeCurr = (curr.y - origin.y) / (curr.x - origin.x);
        return slopeCurr >= slopeTop && slopeCurr <= slopeBottom;
    }

    function isAimingAtDetail(picker, x, y) {
        if (picker.dataset.pickerLayout === 'stepped') return false;
        const detail = picker.querySelector('[data-chat-model-detail]');
        if (!detail) return false;
        const rect = detail.getBoundingClientRect();
        if (!rect.width || !rect.height) return false;
        const history = stateOf(picker).history;
        if (!history.length) return false;
        const curr = { x, y };
        const earliest = history[0];
        const previous = history.length >= 2 ? history[history.length - 2] : earliest;
        return aimsIntoTriangle(earliest, curr, rect) || aimsIntoTriangle(previous, curr, rect);
    }

    function filter(picker, query) {
        const visible = rows(picker).filter(row => {
            row.parentElement.hidden = !row.dataset.modelSearch.includes(query);
            return !row.parentElement.hidden;
        });
        const empty = picker.querySelector('.chat-model-empty');
        if (empty) empty.hidden = !!visible.length;
        preview(picker, query ? visible[0]?.dataset.id : picker.dataset.preview);
    }

    window.syncScenarioModels = (picker, ordered, wanted) => {
        const list = picker.querySelector('.chat-model-list');
        const auto = list.firstElementChild;
        list.replaceChildren(auto);
        for (const model of ordered) {
            const item = auto.cloneNode(true);
            const button = item.querySelector('button');
            button.dataset.id = button.value = String(model.id);
            button.dataset.source = model.source || '';
            button.toggleAttribute('data-inactive', model.is_active === false);
            button.disabled = auto.querySelector('button').disabled || model.is_active === false;
            button.querySelector('span').textContent = model.name;
            button.title = [model.source_label, model.capability_label].filter(Boolean).join(' · ');
            button.dataset.modelSearch = (model.name + ' ' + button.title).toLowerCase();
            list.append(item);
        }
        picker.querySelector('#sc-model-id').value = wanted;
        markSelected(picker, wanted);
        if (picker.open) syncCreditsHeight(picker);
    };

    function markSelected(picker, id) {
        for (const row of rows(picker)) {
            const active = row.dataset.id === id;
            row.classList.toggle('is-current', active);
            row.setAttribute('aria-pressed', String(active));
            if (active) {
                const label = picker.querySelector('.chat-model-trigger-label');
                const name = row.querySelector('.chat-model-option-name');
                if (label && name) label.textContent = name.textContent;
            }
        }
        picker.dataset.preview = id;
        showCredits(picker, id);
    }

    document.addEventListener('pointerdown', event => {
        const picker = event.target.closest(selector);
        if (!picker) return;
        const touchLike = event.pointerType === 'touch' || event.pointerType === 'pen';
        picker.dataset.inputMode = touchLike ? 'touch' : 'mouse';
        syncLayout(picker, { resetStep: !picker.open });
    }, true);

    document.addEventListener('pointermove', event => {
        if (event.pointerType === 'touch') return;
        const picker = event.target.closest(selector);
        if (!picker?.open || !hasDetail(picker)) return;
        if (event.pointerType === 'mouse' && picker.dataset.inputMode === 'touch') {
            picker.dataset.inputMode = 'mouse';
            syncLayout(picker);
        }
        if (picker.dataset.pickerLayout === 'stepped') return;
        if (event.target.closest('[data-chat-model-detail]')) {
            clearAimTimer(picker);
            return;
        }
        recordPointer(picker, event.clientX, event.clientY);
    }, { passive: true });

    document.addEventListener('toggle', event => {
        const picker = event.target;
        if (!picker.matches(selector)) return;
        clearAimTimer(picker);
        stateOf(picker).history.length = 0;
        const host = needsLayoutSync(picker) ? layoutHost(picker) : null;
        if (!picker.open) {
            if (picker.dataset.pickerLayout === 'stepped') picker.dataset.step = 'list';
            syncCreditsHeight(picker);
            if (host && !openPickers(host).length) layoutObserver?.unobserve(host);
            return;
        }
        syncLayout(picker, { resetStep: true });
        if (host) layoutObserver?.observe(host);
        const focusedOption = document.activeElement?.closest?.('[data-chat-model-option]');
        const activeOption = (focusedOption && picker.contains(focusedOption))
            ? focusedOption
            : rows(picker).find(row => row.classList.contains('is-current'));
        const search = picker.querySelector('input[type=search]');
        if (search) search.value = '';
        filter(picker, '');
        if (activeOption && activeOption.dataset.id !== picker.dataset.activePreview) {
            preview(picker, activeOption.dataset.id);
        } else {
            showCredits(picker, activeOption?.dataset.id);
        }
        syncCreditsHeight(picker);
        if (!picker.classList.contains('picker-chat')) picker.scrollIntoView({ block: 'nearest' });
    }, true);

    document.addEventListener('input', event => {
        if (event.target.matches(selector + ' input[type=search]')) {
            filter(event.target.closest(selector), event.target.value.trim().toLowerCase());
        }
    });

    document.addEventListener('mouseover', event => {
        const picker = event.target.closest(selector);
        if (!picker?.open) return;
        if (event.sourceCapabilities?.firesTouchEvents || picker.dataset.inputMode === 'touch') return;
        if (picker.dataset.pickerLayout === 'stepped') return;
        if (event.target.closest('[data-chat-model-detail]')) {
            clearAimTimer(picker);
            return;
        }
        const row = event.target.closest('[data-chat-model-option]');
        if (!row) return;
        const nextId = row.dataset.id ?? '';
        if (nextId === picker.dataset.activePreview) {
            clearAimTimer(picker);
            return;
        }
        if (isAimingAtDetail(picker, event.clientX, event.clientY)) {
            const state = stateOf(picker);
            if (state.pendingId === nextId) return;
            clearAimTimer(picker);
            state.pendingId = nextId;
            state.aimTimer = setTimeout(() => {
                state.aimTimer = null;
                state.pendingId = null;
                if (picker.open && row.matches(':hover')) {
                    preview(picker, nextId);
                }
            }, AIM_DELAY_MS);
            return;
        }
        clearAimTimer(picker);
        preview(picker, nextId);
    });

    document.addEventListener('focusin', event => {
        const row = event.target.closest('[data-chat-model-option]');
        if (!row) return;
        const picker = row.closest(selector);
        if (!picker?.open) return;
        if (picker.dataset.pickerLayout === 'stepped') {
            showCredits(picker, row.dataset.id);
            return;
        }
        clearAimTimer(picker);
        preview(picker, row.dataset.id);
    });

    document.addEventListener('keydown', event => {
        const picker = event.target.closest(selector);
        if (!picker?.open) return;
        if (event.key === 'Escape') {
            if (picker.dataset.pickerLayout === 'stepped' && picker.dataset.step === 'detail') {
                event.preventDefault();
                setStep(picker, 'list');
                return;
            }
            picker.open = false;
            picker.querySelector('summary').focus();
        }
        if (event.key === 'Enter' && event.target.type === 'search') event.preventDefault();
        if (event.key === 'ArrowRight') {
            const row = event.target.closest('[data-chat-model-option]');
            if (!row) return;
            if (picker.dataset.pickerLayout === 'stepped' && row.dataset.hasEfforts === 'true') {
                event.preventDefault();
                preview(picker, row.dataset.id);
                setStep(picker, 'detail');
                return;
            }
            picker.querySelector('[data-detail]:not([hidden]) button[aria-pressed=true]')?.focus();
        }
        if (event.key === 'ArrowLeft' && picker.dataset.pickerLayout === 'stepped' && picker.dataset.step === 'detail') {
            event.preventDefault();
            setStep(picker, 'list');
        }
    });

    document.addEventListener('click', event => {
        const picker = event.target.closest(selector);
        for (const open of document.querySelectorAll(selector + '[open]')) {
            if (open !== picker) open.open = false;
        }
        if (!picker) return;

        if (event.target.closest('summary')) {
            syncLayout(picker, { resetStep: !picker.open });
            return;
        }

        if (event.target.closest('[data-chat-model-back]')) {
            event.preventDefault();
            setStep(picker, 'list');
            return;
        }

        const button = event.target.closest('[data-chat-model-option], .chat-effort button');
        if (!button) return;

        syncLayout(picker);

        // Sequential touch/mobile flow: Step 1 (model list) -> Step 2 (reasoning efforts).
        if (
            button.matches('[data-chat-model-option]')
            && picker.dataset.pickerLayout === 'stepped'
            && picker.dataset.step !== 'detail'
            && button.dataset.hasEfforts === 'true'
        ) {
            event.preventDefault();
            clearAimTimer(picker);
            preview(picker, button.dataset.id);
            setStep(picker, 'detail');
            return;
        }

        if (button.type === 'submit') return;
        const [id] = button.value.split(':');
        const section = [...picker.querySelectorAll('[data-detail]')].find(el => el.dataset.detail === id);
        if (section) {
            for (const level of section.querySelectorAll('.chat-effort button')) {
                level.setAttribute('aria-pressed', String(level.value === button.value));
            }
        }
        markSelected(picker, id);

        const input = picker.querySelector('input[type=hidden]');
        if (input) {
            input.value = id;
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        picker.open = false;
        picker.querySelector('summary').focus();
    });

    document.addEventListener('model-picker:saved', event => {
        const picker = event.target;
        if (!picker.matches(selector + '.picker-chat')) return;
        const { model_id, effort, label, attachment_policy } = event.detail;
        const id = String(model_id ?? '');
        picker.dataset.creditEffort = effort || '';
        const options = new Map(rows(picker).map(row => [row.dataset.id, row]));
        for (const section of picker.querySelectorAll('[data-detail]')) {
            const levels = [...section.querySelectorAll('.chat-effort button')];
            if (!levels.length) continue;
            const modelId = section.dataset.detail;
            const chosen = (modelId === id && levels.find(level => level.dataset.effort === effort)) || levels[0];
            for (const level of levels) level.setAttribute('aria-pressed', String(level === chosen));
            const row = options.get(modelId);
            if (row) row.value = chosen.value;
        }
        markSelected(picker, id);
        if (label) picker.querySelector('.chat-model-trigger-label').textContent = label;
        picker.dataset.preview = id || String(attachment_policy.model_id ?? '');
        preview(picker, picker.dataset.preview);
        showCredits(picker, id);
        const restoreFocus = picker.open && picker.contains(document.activeElement);
        picker.open = false;
        if (restoreFocus) picker.querySelector('summary').focus({ preventScroll: true });
    });

    const openPickers = (host = document) => [...host.querySelectorAll(selector + '[open]')].filter(needsLayoutSync);
    const syncOpenLayouts = () => openPickers().forEach(picker => {
        syncLayout(picker);
        syncCreditsHeight(picker);
    });

    // Observe the containing block, not the popover whose width changes with its layout.
    const layoutObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
        for (const { target } of entries) {
            const open = target.isConnected ? openPickers(target) : [];
            if (!open.length) layoutObserver.unobserve(target);
            for (const picker of open) {
                syncLayout(picker);
                syncCreditsHeight(picker);
            }
        }
    }) : null;
    if (!layoutObserver) window.addEventListener('resize', syncOpenLayouts, { passive: true });
    coarseMedia.addEventListener?.('change', syncOpenLayouts);

    const initPickers = () => {
        for (const picker of document.querySelectorAll(selector)) {
            syncLayout(picker, { resetStep: true });
            showCredits(picker, picker.querySelector('.is-current')?.dataset.id);
        }
    };
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initPickers, { once: true });
    } else {
        initPickers();
    }
})();
