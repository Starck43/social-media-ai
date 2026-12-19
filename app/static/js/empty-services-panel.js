(() => {
    'use strict';

    const layout = document.querySelector('[data-empty-services-layout]');
    const panel = document.querySelector('[data-services-panel]');
    const toggles = [...document.querySelectorAll('[data-services-panel-toggle]')];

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
})();
