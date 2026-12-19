(() => {
    const selector = '[data-chat-model-picker]';
    const NARROW_BREAKPOINT = 460;
    const AIM_DELAY_MS = 220;
    const AIM_HISTORY_MS = 350;
    const AIM_MARGIN_PX = 24;
    const coarseMedia = typeof window.matchMedia === 'function'
        ? window.matchMedia('(hover: none), (pointer: coarse)')
        : { matches: false };
    const states = new WeakMap();

    const rows = picker => [...picker.querySelectorAll('[data-chat-model-option]')];
    const hasDetail = picker => Boolean(picker.querySelector('[data-chat-model-detail]'));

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

    function isNarrow(picker) {
        const host = picker.closest('.chat-composer-bar, .chat-composer, .chat-page') || picker.parentElement;
        const width = host?.getBoundingClientRect().width || window.innerWidth;
        return width <= NARROW_BREAKPOINT;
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
                picker.dataset.step = 'list';
            }
        } else {
            picker.dataset.pickerLayout = 'split';
            delete picker.dataset.step;
        }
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
            const activeId = picker.dataset.activePreview ?? picker.dataset.preview ?? '';
            const row = rows(picker).find(el => el.dataset.id === activeId && !el.parentElement.hidden)
                || picker.querySelector('input[type=search]');
            row?.focus();
        }
    }

    function preview(picker, id) {
        const targetId = id ?? '';
        picker.dataset.activePreview = targetId;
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
            button.querySelector('span').textContent = model.name;
            button.title = [model.source_label, model.capability_label].filter(Boolean).join(' · ');
            button.dataset.modelSearch = (model.name + ' ' + button.title).toLowerCase();
            list.append(item);
        }
        picker.querySelector('#sc-model-id').value = wanted;
        markSelected(picker, wanted);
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
        if (!picker.open) {
            if (picker.dataset.pickerLayout === 'stepped') picker.dataset.step = 'list';
            return;
        }
        syncLayout(picker, { resetStep: true });
        const search = picker.querySelector('input[type=search]');
        if (search) search.value = '';
        filter(picker, '');
        if (!picker.classList.contains('picker-chat')) picker.scrollIntoView({ block: 'nearest' });
    }, true);

    document.addEventListener('input', event => {
        if (event.target.matches(selector + ' input[type=search]')) {
            filter(event.target.closest(selector), event.target.value.trim().toLowerCase());
        }
    });

    document.addEventListener('mouseover', event => {
        const picker = event.target.closest(selector);
        if (!picker?.open || !hasDetail(picker)) return;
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
        if (!picker?.open || picker.dataset.pickerLayout === 'stepped') return;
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

        const [id] = button.value.split(':');
        const section = [...picker.querySelectorAll('[data-detail]')].find(el => el.dataset.detail === id);
        if (section) {
            for (const level of section.querySelectorAll('.chat-effort button')) {
                level.setAttribute('aria-pressed', String(level.value === button.value));
            }
        }
        markSelected(picker, id);
        if (button.type === 'submit') return;

        const input = picker.querySelector('input[type=hidden]');
        if (input) {
            input.value = id;
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        picker.open = false;
        picker.querySelector('summary').focus();
    });

    window.addEventListener('resize', () => {
        for (const open of document.querySelectorAll(selector + '[open]')) {
            syncLayout(open);
        }
    }, { passive: true });

    const initPickers = () => {
        for (const picker of document.querySelectorAll(selector)) {
            syncLayout(picker, { resetStep: true });
        }
    };
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initPickers, { once: true });
    } else {
        initPickers();
    }
})();
