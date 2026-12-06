/* Source list and edit dialogs. Mutations stay inside an open dialog. */
(() => {
    'use strict';
    const listDialog = document.getElementById('sources-dialog');
    const detailDialog = document.getElementById('source-detail-dialog');
    if (!listDialog || !detailDialog) return;
    const listBody = listDialog.querySelector('[data-sources-dialog-content]');
    const detailBody = detailDialog.querySelector('[data-source-detail-content]');

    const open = dialog => {
        if (dialog.open) return;
        dialog.showModal();
        dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', {
            detail: { dialog }, bubbles: true, composed: true,
        }));
    };

    const loading = text => `<p class="sources-dialog-loading">${text}</p>`;

    const load = async (dialog, body, url, label) => {
        body.innerHTML = loading('Загрузка…');
        open(dialog);
        try {
            const response = await fetch(url, {
                credentials: 'same-origin',
                headers: { 'X-Sources-Dialog': '1' },
            });
            if (!response.ok) {
                body.innerHTML = loading('Не удалось загрузить источники. Обновите страницу.');
                return;
            }
            body.innerHTML = await response.text();
            if (window.htmx && typeof window.htmx.process === 'function') {
                window.htmx.process(body);
            }
            body.querySelector('h2, button, a, input, select, textarea')?.focus({ preventScroll: true });
        } catch (_) {
            body.innerHTML = loading('Нет связи с сервером. Попробуйте ещё раз.');
        }
        if (label) dialog.setAttribute('aria-label', label);
    };

    document.addEventListener('click', event => {
        const listTrigger = event.target.closest('[data-sources-dialog-open]');
        if (listTrigger) {
            event.preventDefault();
            load(listDialog, listBody, listTrigger.dataset.sourcesDialogUrl, 'Источники');
            return;
        }
        const detailTrigger = event.target.closest('[data-source-dialog-url]');
        if (detailTrigger) {
            event.preventDefault();
            load(detailDialog, detailBody, detailTrigger.dataset.sourceDialogUrl, 'Источник');
        }
    });
})();
