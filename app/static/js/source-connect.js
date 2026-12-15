(() => {
    'use strict';
    const dialog = document.querySelector('#source-connect-dialog');
    if (!dialog) return;
    const content = dialog.querySelector('[data-connect-content]');
    const progress = dialog.querySelector('[data-connect-progress]');
    const returning = dialog.querySelector('[data-connect-return]');
    const endpoint = '/web/settings?tab=connections';
    let platform, pending;

    async function load(url = endpoint, body = null) {
        if (pending) return;
        const request = new AbortController();
        pending = request;
        returning.hidden = true;
        progress.hidden = false;
        progress.querySelector('[data-connect-message]').textContent = body ? 'Отправляем данные…' : 'Проверяем доступ…';
        content.setAttribute('aria-busy', 'true');
        content.replaceChildren();
        try {
            const response = await fetch(url, {
                method: body ? 'POST' : 'GET', body, credentials: 'same-origin', mode: 'same-origin',
                headers: {'X-Source-Connect': platform}, cache: 'no-store',
                signal: AbortSignal.any([request.signal, AbortSignal.timeout(45000)]),
            });
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (request !== pending || !dialog.open) return;
            // Only mount a server-rendered step for this service. A sign-in page
            // or an unrelated redirect must never replace the dialog.
            const step = fragment.body.firstElementChild;
            if (step?.dataset.connectorPlatform !== platform) throw new Error();
            content.replaceChildren(step);
            content.dispatchEvent(new CustomEvent('shell:popover-mount', {bubbles:true}));
        } catch {
            if (request !== pending || !dialog.open) return;
            content.textContent = body
                ? 'Результат не подтверждён. Проверьте состояние подключения перед повторной отправкой.'
                : 'Сервис недоступен. Проверьте права и обновите страницу.';
        } finally {
            if (request === pending) {
                pending = null;
                progress.hidden = true;
                content.removeAttribute('aria-busy');
                content.focus({preventScroll:true});
            }
        }
    }

    dialog.addEventListener('app:shell-dialog-open', () => {
        platform = dialog.shellLauncher.dataset.sourceConnect;
        const service = [...document.querySelectorAll('.source-services [data-source-connect]')]
            .find(button => button.dataset.sourceConnect === platform);
        dialog.querySelector('h2').textContent = service?.textContent.trim() || 'Подключение сервиса';
        load();
    });
    dialog.addEventListener('close', () => {
        pending?.abort();
        pending = null;
        content.replaceChildren();
    });
    dialog.addEventListener('submit', event => {
        const form = event.target;
        if (form.matches('[data-connect-external]')) {
            returning.hidden = false;
            // Native OAuth and isolated cloud folder pickers run in their own
            // browsing context. Clear the local secret once the browser posts.
            setTimeout(() => form.reset(), 0);
            return;
        }
        event.preventDefault();
        load(form.action, new URLSearchParams(new FormData(form, event.submitter)));
    });
    dialog.addEventListener('click', event => {
        if (event.target.closest('[data-connect-refresh]')) load();
        if (event.target.closest('[data-connect-external]')) returning.hidden = false;
        const status = event.target.closest('a[href^="/web/settings/telegram-accounts/workspace/login/"]');
        if (status) {
            event.preventDefault();
            load(status.href);
        }
    });
    // The callback contains no approval flag. Re-read the authenticated card.
    if (location.hash.startsWith('#connect-')) {
        document.addEventListener('DOMContentLoaded', () => {
            const target = location.hash.slice('#connect-'.length);
            const launcher = [...document.querySelectorAll('[data-sources-connect-panel] [data-source-connect]')]
                .find(button => button.dataset.sourceConnect === target);
            if (!launcher) return;
            launcher.click();
            if (!launcher.getClientRects().length) {
                dialog.shellLauncher = document.querySelector('.source-connect-trigger');
            }
        }, {once:true});
    }
})();
