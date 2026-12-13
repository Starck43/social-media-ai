(() => {
    const selector = '[data-chat-model-picker]';
    const rows = picker => [...picker.querySelectorAll('[data-chat-model-option]')];

    function preview(picker, id) {
        for (const section of picker.querySelectorAll('[data-detail]')) {
            section.hidden = section.dataset.detail !== id;
        }
    }

    function filter(picker, query) {
        const visible = rows(picker).filter(row => {
            row.parentElement.hidden = !row.dataset.modelSearch.includes(query);
            return !row.parentElement.hidden;
        });
        picker.querySelector('.chat-model-empty').hidden = !!visible.length;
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
            if (active) picker.querySelector('.chat-model-trigger-label').textContent =
                row.querySelector('.chat-model-option-name').textContent;
        }
        picker.dataset.preview = id;
    }

    document.addEventListener('toggle', event => {
        const picker = event.target;
        if (!picker.matches(selector) || !picker.open) return;
        picker.querySelector('input[type=search]').value = '';
        filter(picker, '');
        if (!picker.classList.contains("picker-chat")) picker.scrollIntoView({ block: "nearest" });
    }, true);

    document.addEventListener('input', event => {
        if (event.target.matches(selector + ' input[type=search]')) {
            filter(event.target.closest(selector), event.target.value.trim().toLowerCase());
        }
    });
    for (const type of ['mouseover', 'focusin']) {
        document.addEventListener(type, event => {
            const row = event.target.closest('[data-chat-model-option]');
            if (row) preview(row.closest(selector), row.dataset.id);
        });
    }
    document.addEventListener('keydown', event => {
        const picker = event.target.closest(selector);
        if (!picker?.open) return;
        if (event.key === 'Escape') {
            picker.open = false;
            picker.querySelector('summary').focus();
        }
        if (event.key === 'Enter' && event.target.type === 'search') event.preventDefault();
        if (event.key === 'ArrowRight' && event.target.closest('[data-chat-model-option]')) {
            picker.querySelector('[data-detail]:not([hidden]) button[aria-pressed=true]')?.focus();
        }
    });
    document.addEventListener('click', event => {
        const picker = event.target.closest(selector);
        for (const open of document.querySelectorAll(selector + '[open]')) {
            if (open !== picker) open.open = false;
        }
        const button = event.target.closest('[data-chat-model-option], .chat-effort button');
        if (!picker || !button) return;
        const [id, effort = ''] = button.value.split(':');
        const section = [...picker.querySelectorAll('[data-detail]')].find(el => el.dataset.detail === id);
        if (section) {
            for (const level of section.querySelectorAll('button')) {
                level.setAttribute('aria-pressed', String(level.value === button.value));
            }
        }
        if (button.type === 'submit') return;
        const input = picker.querySelector('input[type=hidden]');
        input.value = id;
        const reasoning = picker.querySelector('[name=agent_reasoning_effort]');
        if (reasoning) {
            reasoning.value = effort;
            rows(picker).find(row => row.dataset.id === id).value = button.value;
        }
        markSelected(picker, id);
        input.dispatchEvent(new Event('input', { bubbles: true }));
        picker.open = false;
        picker.querySelector('summary').focus();
    });
})();
