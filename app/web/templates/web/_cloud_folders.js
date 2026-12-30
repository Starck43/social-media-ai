(() => {
    const scheme = window.matchMedia('(prefers-color-scheme: dark)');
    // Read only the existing shell preference. Never persist a path or picker state.
    function theme() {
        let mode;
        try { mode = localStorage.getItem('theme'); } catch (_) { /* storage disabled */ }
        document.documentElement.classList.toggle('dark', mode === 'dark' || (mode !== 'light' && scheme.matches));
    }
    window.addEventListener('storage', event => {
        if (event.key === 'theme' || event.key === null) theme();
    });
    theme();
    scheme.addEventListener('change', theme);

    // Bind just the shared listbox markup. The private page cannot load shell.js.
    let active;
    function bindAccess(picker, access, change) {
        const trigger = picker.querySelector('[data-popover-trigger]');
        const panel = picker.querySelector('[role=listbox]');
        const input = picker.querySelector('[data-popover-value]');
        const options = [...panel.querySelectorAll('[role=option]')];
        function select(value) {
            input.value = value;
            for (const option of options) {
                const selected = option.dataset.popoverOption === value;
                option.setAttribute('aria-selected', String(selected));
                if (selected) {
                    picker.querySelector('[data-popover-label]').textContent =
                        option.querySelector('[data-popover-option-label]').textContent;
                }
            }
        }
        function close() {
            panel.hidden = true;
            trigger.setAttribute('aria-expanded', 'false');
            active = null;
        }
        function open() {
            active?.close();
            active = {picker, close};
            panel.hidden = false;
            trigger.setAttribute('aria-expanded', 'true');
            const rect = trigger.getBoundingClientRect();
            panel.classList.toggle('above', innerHeight - rect.bottom < panel.offsetHeight + 80 &&
                rect.top > panel.offsetHeight + 8);
            panel.querySelector('[aria-selected=true]').focus();
        }
        select(access);
        trigger.addEventListener('click', () => panel.hidden ? open() : close());
        for (const option of options) {
            option.tabIndex = -1;
            option.addEventListener('click', () => {
                select(option.dataset.popoverOption);
                change(input.value);
                close();
                trigger.focus();
            });
        }
        picker.addEventListener('keydown', event => {
            const index = options.indexOf(event.target);
            if (event.key === 'Escape' && !panel.hidden) {
                close();
                trigger.focus();
            } else if (['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) {
                event.preventDefault();
                if (panel.hidden) return open();
                const delta = event.key === 'ArrowDown' ? 1 : -1;
                const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1 :
                    (index + delta + options.length) % options.length;
                options[next].focus();
            }
        });
    }
    function dismiss(event) {
        if (active && !active.picker.contains(event.target)) active.close();
    }
    document.addEventListener('focusin', dismiss);
    document.addEventListener('click', dismiss);

    const root = document.querySelector('[name=access]');
    if (root) {
        const initial = root.value;
        bindAccess(root.closest('[data-popover-select]'), initial, value => {
            root.form.querySelector('[type=submit]').disabled = value === initial;
        });
    }

    const field = document.querySelector('[name=choices]');
    if (!field) return;
    const entries = new Map();
    const marks = [...document.querySelectorAll('[data-folder]')];
    const list = document.querySelector('[data-folders]');
    const title = document.querySelector('#selection-title');
    const limit = 10;
    let serial = 0;

    function sync() {
        const count = entries.size;
        document.querySelector('[data-selection]').hidden = !count;
        document.querySelector('.cloud-save').hidden = !count;
        document.querySelector('[data-count]').textContent = count + ' из ' + limit;
        document.querySelectorAll('[data-single]').forEach(el => el.hidden = count > 0);
        const paths = [...entries.keys()];
        for (const mark of marks) {
            const path = mark.dataset.folder;
            const overlaps = paths.some(other => path.startsWith(other + '/') || other.startsWith(path + '/'));
            mark.checked = entries.has(path);
            mark.disabled = !mark.checked && (count >= limit || overlaps);
            mark.closest('label').title = overlaps ? 'Уже выбрана родительская или вложенная папка' : '';
        }
        field.value = JSON.stringify(Array.from(entries, ([path, item]) => ({path, access: item.access})));
    }
    function remove(path) {
        entries.get(path).row.remove();
        entries.delete(path);
        sync();
    }
    function add(path, access) {
        if (entries.has(path) || entries.size >= limit) return;
        const row = document.querySelector('#selected-folder').content.firstElementChild.cloneNode(true);
        row.querySelector('bdi').textContent = path;
        const item = {row, access};
        entries.set(path, item);
        const id = 'selection-' + (++serial);
        const trigger = row.querySelector('[data-popover-trigger]');
        const panel = row.querySelector('[role=listbox]');
        trigger.id = id + '-trigger';
        panel.id = id + '-popover';
        row.querySelector('[data-popover-label]').id = id + '-value';
        trigger.setAttribute('aria-controls', panel.id);
        trigger.setAttribute('aria-describedby', id + '-value');
        trigger.setAttribute('aria-label', 'Доступ к папке ' + path);
        panel.setAttribute('aria-label', 'Доступ к папке ' + path);
        bindAccess(row.querySelector('[data-popover-select]'), access, value => {
            item.access = value;
            sync();
        });
        const button = row.querySelector('[data-remove]');
        button.setAttribute('aria-label', 'Убрать папку ' + path);
        button.addEventListener('click', () => {
            remove(path);
            const target = entries.size ? title : marks.find(mark => mark.dataset.folder === path);
            (target || document.querySelector('h1')).focus();
        });
        list.append(row);
    }
    for (const choice of JSON.parse(field.value)) add(choice.path, choice.access);
    for (const mark of marks) {
        mark.closest('label').hidden = false;
        mark.addEventListener('change', () => {
            if (!mark.checked) return remove(mark.dataset.folder);
            add(mark.dataset.folder, 'list');
            sync();
        });
    }
    sync();
    document.querySelector('[data-review]').addEventListener('click', () => {
        title.focus();
        title.scrollIntoView({block: 'start'});
    });
    document.addEventListener('submit', event => {
        if (event.target.hasAttribute('data-single') && entries.size) return event.preventDefault();
        if (event.target !== field.form) {
            let copy = event.target.querySelector('[name=choices]');
            if (!copy) {
                copy = field.cloneNode();
                event.target.append(copy);
            }
            copy.value = field.value;
        }
    });
})();
