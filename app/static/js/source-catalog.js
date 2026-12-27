(() => {
    'use strict';
    const createForm = document.querySelector('[data-source-create-form]');
    if (createForm) {
        const platform = createForm.elements.namedItem('platform');
        const types = createForm.elements.namedItem('source_type');
        const rules = JSON.parse(createForm.dataset.sourceFieldRules).platforms;
        const syncTypes = () => {
            const allowed = rules[platform.value]?.source_types || [];
            for (const option of types.options) option.hidden = option.disabled = !allowed.includes(option.value);
            if (!allowed.includes(types.value)) types.value = allowed[0] || '';
        };
        const preset = new URLSearchParams(location.search);
        const provider = preset.get("platform");
        const kind = preset.get("source_type");
        const address = preset.get("external_id") || "";
        if (rules[provider]?.source_types?.includes(kind) && /^[a-zA-Z0-9_-]{1,100}$/.test(address)) {
            platform.value = provider;
            types.value = kind;
            createForm.elements.namedItem("external_id").value = address;
        }
        platform.addEventListener('change', syncTypes);
        syncTypes();
    }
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
    if (search) search.value = initial.get('source_query') || '';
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
        if (!search) return;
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
    search?.addEventListener('input', () => { apply(); rememberFilters(); });
    searchForm?.addEventListener('submit', event => {
        event.preventDefault();
        apply();
    });
    for (const button of filters) button.addEventListener('click', () => {
        filter = button.dataset.sourceFilter;
        rememberFilters();
        apply();
    });
    catalog.querySelector('[data-source-reset]')?.addEventListener('click', () => {
        filter = 'all';
        search.value = '';
        rememberFilters();
        apply();
        search.focus();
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
        const maxWidth = Math.max(120, window.innerWidth - 16);
        menu.style.maxWidth = `${maxWidth}px`;
        const menuWidth = Math.min(menu.getBoundingClientRect().width || menu.offsetWidth || 216, maxWidth);
        if (rect.right - menuWidth >= 8) {
            menu.style.left = 'auto';
            menu.style.right = `${Math.max(8, window.innerWidth - rect.right)}px`;
        } else {
            menu.style.right = 'auto';
            menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - menuWidth - 8))}px`;
        }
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

    const workspaceGrid = document.querySelector('[data-source-workspace-grid]');
    const sandboxToggle = document.querySelector('[data-source-sandbox-toggle]');
    const sandboxPanel = workspaceGrid?.querySelector('[data-source-sandbox-panel]');
    const sandboxLayer = sandboxPanel?.closest('dialog');
    const sandboxClose = sandboxPanel?.querySelector('[data-source-sandbox-close]');
    const sandboxFrame = sandboxPanel?.querySelector('[data-source-sandbox-frame]');
    const sandboxLoader = sandboxPanel?.querySelector('[data-source-sandbox-loader]');
    if (workspaceGrid && sandboxToggle && sandboxPanel && sandboxLayer) {
        const wide = window.matchMedia('(min-width: 64rem)');
        let sandboxOpen = false;

        const syncSandboxLayer = () => {
            if (sandboxLayer.open && (sandboxPanel.hidden || sandboxLayer.matches(':modal') === wide.matches)) {
                sandboxLayer.close();
            }
            if (sandboxPanel.hidden || sandboxLayer.open) return;
            if (wide.matches) sandboxLayer.open = true;
            else sandboxLayer.showModal();
        };

        const ensureSandboxLoaded = () => {
            if (!sandboxFrame || sandboxFrame.hasAttribute('src')) return;
            const url = sandboxToggle.dataset.sandboxUrl || '/web/tasks/discovery/sandbox?embedded=1';
            if (sandboxLoader) sandboxLoader.hidden = false;
            sandboxFrame.setAttribute('aria-busy', 'true');
            sandboxFrame.src = url;
        };

        sandboxFrame?.addEventListener('load', () => {
            if (sandboxLoader) sandboxLoader.hidden = true;
            sandboxFrame.setAttribute('aria-busy', 'false');
            try {
                if (sandboxFrame.contentDocument?.body) {
                    sandboxFrame.contentDocument.body.dataset.embedded = '1';
                }
            } catch (_) {}
        });

        const setSandboxOpen = (open, userAction = true, settled = false) => {
            if (!open && sandboxOpen && userAction && !settled) {
                sandboxPanel.classList.add('ui-panel-motion', 'ui-panel-away');
                const animations = sandboxPanel.getAnimations();
                if (animations.length) {
                    Promise.allSettled(animations.map(a => a.finished)).then(() => {
                        if (!sandboxOpen || !sandboxPanel.classList.contains('ui-panel-away')) return;
                        setSandboxOpen(false, true, true);
                    });
                    return;
                }
            }
            sandboxPanel.classList.remove('ui-panel-away');
            sandboxOpen = open;
            sandboxPanel.hidden = !open;
            workspaceGrid.classList.toggle('has-open-sidebar', open);
            sandboxToggle.setAttribute('aria-expanded', String(open));
            if (open) {
                ensureSandboxLoaded();
                if (userAction) sandboxPanel.classList.add('ui-panel-motion', 'ui-panel-away');
                syncSandboxLayer();
                if (sandboxPanel.classList.contains('ui-panel-away')) {
                    sandboxPanel.getBoundingClientRect();
                    sandboxPanel.classList.remove('ui-panel-away');
                }
                if (userAction) sandboxClose?.focus({ preventScroll: true });
            } else {
                syncSandboxLayer();
                if (userAction) sandboxToggle.focus({ preventScroll: true });
            }
        };

        sandboxToggle.addEventListener('click', () => setSandboxOpen(!sandboxOpen));
        sandboxClose?.addEventListener('click', () => setSandboxOpen(false));
        sandboxLayer.addEventListener('cancel', event => {
            event.preventDefault();
            setSandboxOpen(false);
        });
        document.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || event.defaultPrevented || !sandboxOpen) return;
            if (document.querySelector('dialog:modal:not(.source-sandbox-layer)')) return;
            event.preventDefault();
            setSandboxOpen(false);
        });
        wide.addEventListener('change', () => {
            if (!sandboxOpen) return;
            syncSandboxLayer();
        });
    }
})();
