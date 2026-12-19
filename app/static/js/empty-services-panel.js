(() => {
    'use strict';

    const layout = document.querySelector('[data-empty-services-layout]');
    const panel = document.querySelector('[data-services-panel]');
    const toggles = [...document.querySelectorAll('[data-services-panel-toggle]')];
    const mobileDialog = document.querySelector('[data-empty-services-dialog]');

    function setPanelOpen(open) {
        if (!layout || !panel) return;
        panel.inert = !open;
        panel.classList.toggle('ui-panel-away', !open);
        if (open) layout.removeAttribute('data-panel-collapsed');
        else layout.setAttribute('data-panel-collapsed', 'true');
        const label = open ? 'Свернуть панель сервисов' : 'Развернуть панель сервисов';
        for (const toggle of toggles) {
            toggle.setAttribute('aria-expanded', String(open));
            toggle.setAttribute('aria-label', label);
            toggle.title = label;
        }
    }

    for (const toggle of toggles) {
        toggle.addEventListener('click', () => {
            setPanelOpen(toggle.getAttribute('aria-expanded') !== 'true');
        });
    }

    document.addEventListener('click', event => {
        const openBtn = event.target.closest('[data-empty-services-open]');
        if (openBtn && mobileDialog) {
            event.preventDefault();
            if (!mobileDialog.open) mobileDialog.showModal();
            return;
        }
        const connectBtn = event.target.closest('[data-empty-services-dialog] [data-dialog-open="source-connect-dialog"]');
        if (connectBtn && mobileDialog && mobileDialog.open) {
            mobileDialog.close();
        }
    });

    mobileDialog?.addEventListener('click', event => {
        if (event.target === mobileDialog) mobileDialog.close();
    });
})();
