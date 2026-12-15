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
    let filter = 'all';
    function apply() {
        const query = search.value.trim().toLowerCase();
        let count = 0;
        for (const {row, text, tags} of rows) {
            row.hidden = !(filter === 'all' || tags.includes(filter)) || !text.includes(query);
            if (!row.hidden) count++;
        }
        for (const section of sections) section.hidden = !section.querySelector('[data-source-row]:not([hidden])');
        catalog.querySelector('[data-source-count]').textContent = 'Показано ' + count + ' из ' + rows.length;
        catalog.querySelector('[data-source-empty]').hidden = count > 0 || !rows.length;
    }
    search.addEventListener('input', apply);
    searchForm?.addEventListener('submit', event => {
        event.preventDefault();
        apply();
    });
    for (const button of filters) button.addEventListener('click', () => {
        filter = button.dataset.sourceFilter;
        for (const item of filters) item.setAttribute('aria-pressed', String(item === button));
        apply();
    });
    apply();

    catalog.addEventListener('submit', async event => {
        const form = event.target;
        if (!form.matches('[data-source-check]')) return;
        event.preventDefault();
        const button = form.querySelector('button');
        if (button.disabled) return;
        const output = form.closest('td').querySelector('output');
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
    const panel = document.querySelector('[data-sources-connect-panel]');
    const panelToggle = document.querySelector('[data-sources-panel-toggle]');
    const layout = document.querySelector('[data-sources-layout]');
    function setConnectPanel(open) {
        if (!panel || !panelToggle || !layout) return;
        panel.hidden = !open;
        if (open) layout.removeAttribute('data-panel-collapsed');
        else layout.setAttribute('data-panel-collapsed', 'true');
        panelToggle.setAttribute('aria-expanded', String(open));
        const label = open ? 'Свернуть панель подключения' : 'Развернуть панель подключения';
        panelToggle.setAttribute('aria-label', label);
        panelToggle.title = label;
    }
    panelToggle?.addEventListener('click', () => setConnectPanel(Boolean(panel && panel.hidden)));

    const connectTrigger = catalog.querySelector('[data-dialog-open]');
    const openConnect = () => {
        if (connectTrigger && connectTrigger.offsetParent !== null) connectTrigger.click();
        else setConnectPanel(true);
    };
    if (location.hash === '#connect') {
        if (document.readyState === 'complete') openConnect();
        else document.addEventListener('DOMContentLoaded', openConnect, { once: true });
    }
})();
