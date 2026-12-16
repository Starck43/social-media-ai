(() => {
    'use strict';
    const catalog = document.querySelector('[data-source-catalog]');
    if (!catalog) return;
    const search = catalog.querySelector('[data-source-search]');
    const searchForm = catalog.querySelector('[data-source-search-form]');
    const filters = catalog.querySelectorAll('[data-source-filter]');
    const sections = catalog.querySelectorAll('[data-source-section]');
    const rows = [...catalog.querySelectorAll('[data-source-row]')].map(row => ({
        row, text: row.textContent.toLowerCase(), tags: row.dataset.sourceRow.split(' '),
    }));
    const initial = new URLSearchParams(location.search);
    let filter = [...filters].find(item => item.dataset.sourceFilter === initial.get('source_filter'))?.dataset.sourceFilter || 'all';
    search.value = initial.get('source_query') || '';
    function rememberParent() {
        const parent = location.pathname + location.search + location.hash;
        for (const field of catalog.querySelectorAll('input[name="return_to"]')) field.value = parent;
    }
    rememberParent();
    window.addEventListener('hashchange', rememberParent);
    function rememberFilters() {
        const url = new URL(location.href);
        if (filter === 'all') url.searchParams.delete('source_filter');
        else url.searchParams.set('source_filter', filter);
        if (search.value) url.searchParams.set('source_query', search.value);
        else url.searchParams.delete('source_query');
        history.replaceState(history.state, '', url);
        rememberParent();
    }
    function apply() {
        const query = search.value.trim().toLowerCase();
        for (const item of filters) item.setAttribute('aria-pressed', String(item.dataset.sourceFilter === filter));
        let count = 0;
        for (const {row, text, tags} of rows) {
            row.hidden = !(filter === 'all' || tags.includes(filter)) || !text.includes(query);
            if (!row.hidden) count++;
        }
        for (const section of sections) section.hidden = !section.querySelector('[data-source-row]:not([hidden])');
        catalog.querySelector('[data-source-count]').textContent = 'Показано ' + count + ' из ' + rows.length;
        catalog.querySelector('[data-source-empty]').hidden = count > 0 || !rows.length;
    }
    search.addEventListener('input', () => { apply(); rememberFilters(); });
    searchForm?.addEventListener('submit', event => {
        event.preventDefault();
        apply();
    });
    for (const button of filters) button.addEventListener('click', () => {
        filter = button.dataset.sourceFilter;
        rememberFilters();
        apply();
    });
    apply();

    document.addEventListener('source:connected', event => {
        for (const item of rows) {
            const row = item.row;
            if (!row.hasAttribute('data-personal-vk') && row.dataset.sourceId !== event.detail.sourceId) continue;
            const dot = row.querySelector('.source-access-dot');
            if (!dot) continue;
            dot.className = 'source-access-dot source-access-dot--ok';
            dot.title = 'Доступ подтверждён';
            dot.setAttribute('aria-label', 'Доступ: ' + dot.title);
            row.querySelector('[data-access-warning]')?.remove();
            if (!row.hasAttribute('data-source-stale')) {
                item.tags = item.tags.filter(tag => tag !== 'attention');
                row.dataset.sourceRow = item.tags.join(' ');
            }
            item.text = row.textContent.toLowerCase();
        }
        apply();
    });

    catalog.addEventListener('submit', async event => {
        const form = event.target;
        if (!form.matches('[data-source-check]')) return;
        event.preventDefault();
        const button = form.querySelector('button');
        if (button.disabled) return;
        const output = form.closest('tr').querySelector('output');
        button.disabled = true;
        output.textContent = 'Проверяем…';
        try {
            const response = await fetch(form.action, {
                method: 'POST', body: new FormData(form), credentials: 'same-origin', redirect: 'error',
                signal: AbortSignal.timeout(15000),
            });
            if (!response.headers.get('content-type')?.startsWith('text/plain') ||
                (!response.ok && response.status !== 403)) throw new Error();
            output.textContent = await response.text();
        } catch {
            output.textContent = 'Не удалось проверить источник. Повторите позже.';
        } finally {
            button.disabled = false;
        }
    });
    // The dialog is replaced by the server on save. Ignore unsaved switch changes.
    const detail = document.getElementById('source-detail-dialog');
    const savedService = () => detail.querySelector('[data-catalog-service]')?.dataset.catalogService;
    let originalService;
    detail?.addEventListener('app:shell-dialog-open', () => { originalService = savedService(); });
    detail?.addEventListener('close', () => {
        if (!detail.open && originalService !== savedService()) location.reload();
    });

    const panel = document.querySelector('[data-sources-connect-panel]');
    const panelToggle = document.querySelector('[data-sources-panel-toggle]');
    const layout = document.querySelector('[data-sources-layout]');
    function setConnectPanel(open) {
        if (!panel || !panelToggle || !layout) return;
        panel.inert = !open;
        panel.classList.toggle('ui-panel-away', !open);
        if (open) layout.removeAttribute('data-panel-collapsed');
        else layout.setAttribute('data-panel-collapsed', 'true');
        panelToggle.setAttribute('aria-expanded', String(open));
        const label = open ? 'Свернуть панель подключения' : 'Развернуть панель подключения';
        panelToggle.setAttribute('aria-label', label);
        panelToggle.title = label;
    }
    panelToggle?.addEventListener('click', () => setConnectPanel(panelToggle.getAttribute('aria-expanded') !== 'true'));

    const connectTrigger = catalog.querySelector('.source-connect-trigger');
    const openConnect = () => {
        // An explicit setup link also serves first-time users with no sources.
        for (const more of document.querySelectorAll('[data-other-services]')) more.open = true;
        if (connectTrigger && connectTrigger.offsetParent !== null) connectTrigger.click();
        else setConnectPanel(true);
    };
    if (location.hash === '#connect') {
        if (document.readyState === 'complete') openConnect();
        else document.addEventListener('DOMContentLoaded', openConnect, { once: true });
    }

    const closeActionMenu = picker => {
        if (!picker) return;
        const trigger = picker.querySelector('[data-popover-trigger]');
        const menu = picker.querySelector('.source-actions-menu');
        if (menu) menu.hidden = true;
        if (trigger) trigger.setAttribute('aria-expanded', 'false');
    };

    const positionActionMenu = picker => {
        const trigger = picker.querySelector('[data-popover-trigger]');
        const menu = picker.querySelector('.source-actions-menu');
        if (!trigger || !menu || menu.hidden) return;
        const rect = trigger.getBoundingClientRect();
        menu.style.position = 'fixed';
        menu.style.left = 'auto';
        const rightGap = Math.max(8, window.innerWidth - rect.right);
        menu.style.right = `${rightGap}px`;
        const menuHeight = menu.offsetHeight || 180;
        const spaceBelow = window.innerHeight - rect.bottom - 8;
        const spaceAbove = rect.top - 8;
        if (spaceBelow < menuHeight && spaceAbove > spaceBelow) {
            menu.style.top = 'auto';
            menu.style.bottom = `${Math.max(8, window.innerHeight - rect.top + 4)}px`;
        } else {
            menu.style.bottom = 'auto';
            menu.style.top = `${Math.min(window.innerHeight - 48, rect.bottom + 4)}px`;
        }
    };

    catalog.addEventListener('click', event => {
        const trigger = event.target.closest('[data-source-actions-menu] [data-popover-trigger]');
        if (trigger) {
            const picker = trigger.closest('[data-source-actions-menu]');
            queueMicrotask(() => positionActionMenu(picker));
            return;
        }
        const menuItem = event.target.closest('[data-source-actions-menu] [role="menuitem"]');
        if (menuItem && !menuItem.disabled) {
            const picker = menuItem.closest('[data-source-actions-menu]');
            if (menuItem.matches('[data-source-dialog-url], [data-unified-task-editor]') || menuItem.closest('[data-source-check]')) {
                queueMicrotask(() => closeActionMenu(picker));
            }
        }
    });

    const closeAllActionMenus = () => {
        catalog.querySelectorAll('[data-source-actions-menu]').forEach(picker => {
            const menu = picker.querySelector('.source-actions-menu');
            if (menu && !menu.hidden) closeActionMenu(picker);
        });
    };
    window.addEventListener('resize', closeAllActionMenus, { passive: true });
    window.addEventListener('scroll', closeAllActionMenus, { passive: true, capture: true });
})();
