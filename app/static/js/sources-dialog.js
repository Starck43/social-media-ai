/* Source list and edit dialogs. Mutations stay inside an open dialog. */
(() => {
    'use strict';
    const listDialog = document.getElementById('sources-dialog');
    const detailDialog = document.getElementById('source-detail-dialog');
    if (!listDialog || !detailDialog) return;
    const listBody = listDialog.querySelector('[data-sources-dialog-content]');
    const detailBody = detailDialog.querySelector('[data-source-detail-content]');
    const detailTitle = detailDialog.querySelector('#source-detail-dialog-title');
    const detailStatus = detailDialog.querySelector('[data-source-dialog-status]');
    const detailStatusLabel = detailDialog.querySelector('[data-source-dialog-status-label]');

    const open = dialog => {
        if (dialog.open) return;
        dialog.showModal();
        dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', {
            detail: { dialog }, bubbles: true, composed: true,
        }));
    };

    const loading = text => `<p class="sources-dialog-loading">${text}</p>`;
    const skeleton = (variant, label) => {
        if (variant === 'form') {
            return `<div class="ui-skeleton-stack" role="status" aria-live="polite">`
                + `<span class="sr-only">${label}</span>`
                + `<span class="ui-skeleton-line ui-skeleton-line--short" aria-hidden="true"></span>`
                + `<span class="ui-skeleton-line ui-skeleton-line--tall" aria-hidden="true"></span>`
                + `<span class="ui-skeleton-line ui-skeleton-line--short" aria-hidden="true"></span>`
                + `<span class="ui-skeleton-line ui-skeleton-line--tall" aria-hidden="true"></span>`
                + `<span class="ui-skeleton-line ui-skeleton-line--mid" aria-hidden="true"></span>`
                + `</div>`;
        }
        const row = `<div class="ui-skeleton-row" aria-hidden="true"><span class="ui-skeleton-circle"></span>`
            + `<div class="ui-skeleton-stack" style="gap:.4rem;padding:0">`
            + `<span class="ui-skeleton-line ui-skeleton-line--title"></span>`
            + `<span class="ui-skeleton-line ui-skeleton-line--mid"></span></div></div>`;
        return `<div class="ui-skeleton-stack" role="status" aria-live="polite"><span class="sr-only">${label}</span>${row}${row}${row}</div>`;
    };

    const syncDetailTitle = () => {
        if (!detailTitle) return;
        const bodyRoot = detailBody.querySelector('#source-detail-body');
        const name = bodyRoot?.dataset?.sourceTitle?.trim();
        detailTitle.textContent = name || 'Источник';
        if (detailStatus && detailStatusLabel) {
            const label = bodyRoot?.dataset?.sourceStatusLabel?.trim() || '';
            const active = bodyRoot?.dataset?.sourceActive === '1';
            detailStatus.hidden = !label;
            detailStatusLabel.textContent = label;
            detailStatus.classList.toggle('ui-positive', active);
            detailStatus.classList.toggle('ui-muted', !active);
        }
    };

    // The editor arrives after the shell's initial scan and is replaced on save.
    const mountPickers = () => {
        syncDetailTitle();
        detailBody.dispatchEvent(new CustomEvent('shell:popover-mount', { bubbles: true }));
        detailBody.dispatchEvent(new CustomEvent('source-detail:mount', { bubbles: true }));
    };
    detailBody.addEventListener('htmx:afterSettle', mountPickers);

    const requests = new WeakMap();
    const load = async (dialog, body, url) => {
        requests.get(dialog)?.abort();
        const request = new AbortController();
        requests.set(dialog, request);
        const isDetail = body === detailBody;
        if (isDetail && detailTitle) {
            detailTitle.textContent = 'Источник';
            if (detailStatus) detailStatus.hidden = true;
        }
        body.innerHTML = skeleton(isDetail ? 'form' : 'list', isDetail ? 'Загрузка источника…' : 'Загрузка источников…');
        open(dialog);
        try {
            const response = await fetch(url, {
                credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', signal: request.signal,
                headers: { 'X-Sources-Dialog': '1' },
            });
            if (response.status === 401 || request.signal.aborted) return;
            if (!response.ok || response.redirected) throw new Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (request.signal.aborted) return;
            const root = fragment.body.firstElementChild;
            if (!root?.matches(body === detailBody ? '#source-detail-body' : '.sources-dialog-content')) {
                throw new Error();
            }
            body.replaceChildren(root);
            open(dialog);
            if (window.htmx && typeof window.htmx.process === 'function') {
                window.htmx.process(body);
            }
            if (body === detailBody) mountPickers();
            body.querySelector('h2, button, a, input, select, textarea')?.focus({ preventScroll: true });
        } catch (_) {
            if (request.signal.aborted) return;
            body.innerHTML = loading('Не удалось загрузить источники. Обновите страницу.');
            open(dialog);
        }
    };

    // Filters can change with replaceState long after the catalog was rendered.
    const preserveCatalog = event => {
        if (!/^\/(?:web\/)?sources\/?$/.test(location.pathname)) return;
        const link = event.target.closest('a[data-unified-task-editor], a[data-source-dialog-url]');
        if (!link || link.origin !== location.origin) return;
        if (link.pathname !== '/web/tasks/new' && !link.matches('[data-source-dialog-url]')) return;
        const url = new URL(link.href);
        url.searchParams.set('return_to', location.pathname + location.search + location.hash);
        link.href = url.href;
    };
    document.addEventListener('click', preserveCatalog, true);
    document.addEventListener('auxclick', preserveCatalog, true);
    document.addEventListener('contextmenu', preserveCatalog, true);

    document.addEventListener('click', event => {
        const listTrigger = event.target.closest('[data-sources-dialog-open]');
        if (listTrigger) {
            event.preventDefault();
            listDialog.shellLauncher = listTrigger;
            load(listDialog, listBody, listTrigger.dataset.sourcesDialogUrl);
            return;
        }
        const detailTrigger = event.target.closest('[data-source-dialog-url]');
        if (detailTrigger) {
            if (detailTrigger.tagName === 'A' && (
                event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0
            )) {
                return;
            }
            event.preventDefault();
            const menu = detailTrigger.closest('[data-shell-popover]');
            if (menu) {
                const panel = menu.querySelector('.shell-popover-panel');
                const trigger = menu.querySelector('[data-popover-trigger]');
                if (panel) panel.hidden = true;
                if (trigger) trigger.setAttribute('aria-expanded', 'false');
            }
            detailDialog.shellLauncher = menu?.querySelector('[data-popover-trigger]') || detailTrigger;
            load(detailDialog, detailBody, detailTrigger.dataset.sourceDialogUrl);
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
