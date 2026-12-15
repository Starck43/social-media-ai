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

    // The editor arrives after the shell's initial scan and is replaced on save.
    const mountPickers = () => detailBody.dispatchEvent(new CustomEvent('shell:popover-mount', { bubbles: true }));
    detailBody.addEventListener('htmx:afterSettle', mountPickers);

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
            if (body === detailBody) mountPickers();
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

    // Deleting inside the wizard dialog refreshes only the dialog over HTMX.
    // The wizard's own source checkboxes live on the page behind it, so the
    // refreshed fragment names the removed row and we drop it here.
    const dropWizardSource = sourceId => {
        const form = document.querySelector('[data-task-editor]');
        if (!form || !sourceId) return;
        const input = form.querySelector(`[name="source_ids"][value="${CSS.escape(sourceId)}"]`);
        const item = input?.closest('.task-editor-source-item');
        if (!item) return;
        item.remove();
        const platform = form.elements.namedItem('platform')?.value || '';
        const visible = Array.from(form.querySelectorAll('[data-source-platform]'))
            .filter(element => element.dataset.sourcePlatform === platform && !element.hidden).length;
        const empty = form.querySelector('[data-sources-empty]');
        if (empty) empty.hidden = visible > 0 || !platform;
    };

    const syncAfterDialogDelete = () => {
        const marker = document.querySelector('[data-sources-dialog-deleted]');
        if (!marker) return;
        const sourceId = marker.dataset.sourcesDialogDeleted;
        marker.remove();
        dropWizardSource(sourceId);
    };
    document.addEventListener('htmx:afterSettle', syncAfterDialogDelete);
})();
