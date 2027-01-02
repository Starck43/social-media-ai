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

    const accessLabels = {list: 'Названия', read: 'Чтение', read_write: 'Чтение и запись'};
    const overlapsPath = (path, other) => path.startsWith(other + '/') || other.startsWith(path + '/');

    function sync() {
        const count = entries.size;
        const visible = new Set(marks.map(mark => mark.dataset.folder));
        for (const [path, item] of entries) item.row.hidden = visible.has(path);
        document.querySelector('[data-selection]').hidden = ![...entries.keys()].some(path => !visible.has(path));
        document.querySelector('[data-batch-save]').hidden = !count;
        document.querySelector('[data-batch-close]').hidden = !!count;
        const counter = document.querySelector('[data-count]');
        counter.textContent = count ? 'Выбрано папок: ' + count : 'Папки не выбраны';
        counter.dataset.selected = String(count > 0);
        document.querySelectorAll('[data-single]').forEach(el => el.hidden = true);
        const paths = [...entries.keys()];
        for (const mark of marks) {
            const path = mark.dataset.folder;
            const item = entries.get(path);
            const overlaps = paths.some(other => overlapsPath(path, other));
            mark.checked = !!item;
            mark.disabled = !item && (count >= limit || overlaps);
            const row = mark.closest('[data-cloud-picker-row]');
            row.querySelector('[data-folder-menu] [data-popover-trigger]').disabled = mark.disabled;
            const status = row.querySelector('[data-folder-access]');
            status.hidden = false;
            status.textContent = item ? accessLabels[item.access] : overlaps ? 'Вложение' : '';
            mark.closest('label').title = overlaps ? 'Уже выбрана родительская или вложенная папка' : '';
            for (const choice of row.querySelectorAll('[data-folder-mode]')) {
                choice.disabled = mark.disabled;
                choice.setAttribute('aria-current', String(choice.dataset.folderMode === (item?.access || 'none')));
            }
        }
        field.value = JSON.stringify(Array.from(entries, ([path, item]) => ({path, access: item.access})));
    }
    function remove(path) {
        const item = entries.get(path);
        if (!item) return;
        item.row.remove();
        entries.delete(path);
        sync();
    }
    function add(path, access) {
        if (entries.has(path) || entries.size >= limit || [...entries.keys()].some(other => overlapsPath(path, other))) return;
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
    // The standalone picker intentionally does not load shell.js. Match its command
    // menu behavior for the row permissions without persistence or extra requests.
    function bindRowMenu(mark, menu) {
        const trigger = menu.querySelector('[data-popover-trigger]');
        const panel = menu.querySelector('[role=menu]');
        const options = [...panel.querySelectorAll('[data-folder-mode]')];
        const enabled = () => options.filter(option => !option.disabled);
        function close() {
            panel.hidden = true;
            trigger.setAttribute('aria-expanded', 'false');
            if (active?.picker === menu) active = null;
        }
        function open() {
            active?.close();
            active = {picker: menu, close};
            panel.hidden = false;
            trigger.setAttribute('aria-expanded', 'true');
            const rect = trigger.getBoundingClientRect();
            panel.classList.toggle('above', innerHeight - rect.bottom < panel.offsetHeight + 8 &&
                rect.top > panel.offsetHeight + 8);
            (enabled().find(option => option.getAttribute('aria-current') === 'true') || enabled()[0])?.focus();
        }
        trigger.disabled = mark.disabled;
        trigger.addEventListener('click', () => panel.hidden ? open() : close());
        menu.addEventListener('keydown', event => {
            const buttons = enabled();
            if (event.key === 'Escape' && !panel.hidden) {
                event.preventDefault();
                close();
                trigger.focus();
            } else if (['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) {
                event.preventDefault();
                if (panel.hidden) return open();
                if (!buttons.length) return;
                const index = buttons.indexOf(document.activeElement);
                const next = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 :
                    (index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length;
                buttons[next].focus();
            }
        });
        for (const option of options) {
            option.addEventListener('click', () => {
                const path = mark.dataset.folder;
                const mode = option.dataset.folderMode;
                const item = entries.get(path);
                if (mark.disabled || option.disabled) return;
                if (mode === 'none') remove(path);
                else if (item) {
                    item.access = mode;
                    sync();
                } else add(path, mode);
                close();
                trigger.focus();
            });
        }
    }
    for (const choice of JSON.parse(field.value)) add(choice.path, choice.access);
    for (const mark of marks) {
        mark.closest('label').hidden = false;
        const host = mark.closest('[data-cloud-picker-row]').querySelector('[data-folder-menu-host]');
        host.hidden = false;
        bindRowMenu(mark, host.querySelector('[data-folder-menu]'));
        mark.addEventListener('change', () => {
            if (!mark.checked) return remove(mark.dataset.folder);
            add(mark.dataset.folder, 'list');
            sync();
        });
    }
    sync();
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
