(() => {
    'use strict';
    const dialog = document.querySelector('#source-connect-dialog');
    if (!dialog) return;
    const content = dialog.querySelector('[data-connect-content]');
    const progress = dialog.querySelector('[data-connect-progress]');
    const returning = dialog.querySelector('[data-connect-return]');
    const endpoint = '/web/settings?tab=connections';
    const launchers = () => document.querySelectorAll('.source-services [data-source-connect]');
    const vkUrl = '/connections/vk/authorize?next=/web/sources%23connect-vk';
    let platform, pending, restoredPlatform, settingsSurface, settingsReturn;
    const validState = new Set(['connected', 'saved', 'renew', 'unavailable', 'add']);
    const contextHeaders = () => {
        const scope = dialog.shellLauncher?.closest('[data-connector-workspace][data-connector-user]');
        return scope ? {'X-App-Workspace': scope.dataset.connectorWorkspace, 'X-App-User': scope.dataset.connectorUser} : {};
    };

    // The popup carries a short-lived, tab-local notification address, never OAuth credentials.
    // OAuth state and authorization remain server-side. Only load() can project a connection.
    const handoffKey = 'settings.connection.return';
    const calendarServices = new Set(['google_calendar', 'yandex_calendar']);
    const popupServices = new Set(['google_drive', 'gmail', 'yandex_mail', 'mailru_mail', ...calendarServices]);
    let stopWaiting;

    const sourceCalendarReturn = ['/web/sources', '/sources'].includes(location.pathname) &&
        location.hash.startsWith('#connect-') && calendarServices.has(location.hash.slice('#connect-'.length));

    function notifySettings() {
        if (!sourceCalendarReturn && !['/web/settings', '/settings'].includes(location.pathname)) return;
        let ticket;
        try {
            ticket = JSON.parse(sessionStorage.getItem(handoffKey));
            const prefix = sourceCalendarReturn ? '#connect-' : '#conn-ws-';
            if (!ticket || location.hash !== prefix + ticket.platform) return;
            sessionStorage.removeItem(handoffKey);
        } catch { return; }
        if (Date.now() >= ticket.until || !popupServices.has(ticket.platform)) return;
        const scope = sourceCalendarReturn ? dialog : document.querySelector('[data-connectors]');
        if (!scope || scope.dataset.connectorUser !== ticket.user ||
            scope.dataset.connectorWorkspace !== ticket.workspace) return;
        const channel = new BroadcastChannel(ticket.name);
        const notice = sourceCalendarReturn ? document.querySelector('.shell-flash-item > span') :
            scope.querySelector('template[data-settings-connector-return]')?.content.querySelector('p');
        channel.onmessage = event => {
            if (event.data === 'received') window.close();
        };
        // Avoid a second dialog and status fetch in the returning popup. If its parent
        // has gone away, keep the ordinary Settings return usable in this window.
        dialog.dataset.connectReturning = location.hash;
        channel.postMessage({notice: notice?.textContent || ''});
        setTimeout(() => {
            channel.close();
            const target = dialog.dataset.connectReturning;
            delete dialog.dataset.connectReturning;
            if (sourceCalendarReturn) restoreSource();
            else if (location.hash === target) window.dispatchEvent(new Event('hashchange'));
        }, 3000);
    }
    notifySettings();

    function startPopup(form, submitter) {
        const scope = settingsSurface ? dialog.shellLauncher?.closest('[data-connectors]') : dialog;
        const user = scope?.dataset.connectorUser;
        const workspace = scope?.dataset.connectorWorkspace;
        if (!popupServices.has(platform) || !user || !workspace || !window.BroadcastChannel ||
            !window.crypto?.randomUUID || form.method !== 'post' || new URL(form.action).origin !== location.origin) return false;
        const w = window.outerWidth || window.innerWidth;
        const h = window.outerHeight || window.innerHeight;
        const width = Math.min(w, 560);
        const height = Math.min(h, 750);
        // Coordinates can be negative on a display to the left of the primary one.
        const left = Math.round(window.screenX + (w - width) / 2);
        const top = Math.round(window.screenY + (h - height) / 2);
        const popup = window.open('about:blank', '_blank', `popup,width=${width},height=${height},left=${left},top=${top}`);
        if (!popup || popup.closed) return false;
        const until = Date.now() + 600000;
        let channel;
        try {
            popup.opener = null;
            const name = crypto.randomUUID();
            channel = new BroadcastChannel(name);
            popup.sessionStorage.setItem(handoffKey, JSON.stringify({name, platform, user, workspace, until}));
            // Submit the validated fields exactly once. Keep the provider away from the original tab.
            const post = popup.document.createElement('form');
            post.method = 'post';
            post.action = form.action;
            for (const [key, value] of new FormData(form, submitter)) {
                const input = popup.document.createElement('input');
                input.type = 'hidden';
                input.name = key;
                input.value = value;
                post.append(input);
            }
            popup.document.body.append(post);
            post.submit();
        } catch {
            channel?.close();
            popup.close();
            return false;
        }
        content.replaceChildren();
        content.setAttribute('aria-busy', 'true');
        progress.querySelector('[data-connect-message]').textContent = 'Ожидаем подтверждения в другом окне…';
        progress.hidden = false;
        let closedSince;
        const timer = setInterval(() => {
            if (Date.now() >= until) return finish('Время ожидания истекло. Проверьте подключение.');
            if (popup.closed && document.hasFocus()) {
                closedSince ??= Date.now();
                if (Date.now() - closedSince > 800) finish('Окно входа закрыто. Проверьте подключение.');
            }
        }, 300);
        stopWaiting = () => {
            clearInterval(timer);
            channel.close();
            stopWaiting = null;
            progress.hidden = true;
            content.removeAttribute('aria-busy');
        };
        function finish(notice) {
            stopWaiting();
            if (dialog.open) load(endpoint, null, notice, false, true);
        }
        channel.onmessage = event => {
            if (typeof event.data?.notice !== 'string') return;
            channel.postMessage('received');
            finish(event.data.notice);
        };
        return true;
    }

    function syncStarterPanel() {
        const panel = document.querySelector('[data-services-panel]');
        const mobile = document.getElementById('empty-services-dialog');
        const empty = panel ? !panel.querySelector('.source-connector') : !mobile;
        if (panel) panel.hidden = empty;
        if (empty && mobile?.open) mobile.close();
        for (const toggle of document.querySelectorAll('[data-services-panel-toggle], [data-empty-services-open], [data-dialog-open="empty-services-dialog"]')) {
            toggle.hidden = empty;
        }
        if (empty) document.querySelector('[data-empty-services-layout]')?.setAttribute('data-panel-collapsed', 'true');
    }

    function syncIndicator(step) {
        const icon = step.querySelector('[data-service-indicator]')?.content.firstElementChild;
        const unavailable = ['connected', 'unavailable'].includes(step.dataset.serviceState);
        for (const button of launchers()) {
            if (button.dataset.sourceConnect !== step.dataset.connectorPlatform) continue;
            if (unavailable) button.remove();
            else if (icon) button.querySelector('.source-service-state')?.replaceWith(icon.cloneNode(true));
        }
        for (const list of document.querySelectorAll('.source-services')) {
            const empty = list.querySelector('[data-no-source-services]');
            if (empty) empty.hidden = Boolean(list.querySelector('.source-connector'));
        }
        syncStarterPanel();
    }

    async function authorizeVK() {
        if (pending) return;
        const status = document.createElement('p');
        status.setAttribute('role', 'status');
        content.replaceChildren(status);
        returning.hidden = true;
        progress.hidden = true;
        content.removeAttribute('aria-busy');
        const verified = await window.authorizeSourceVK(vkUrl, status, status, {...contextHeaders(), ...dialog.shellLauncher?.searchContext});
        if (!status.isConnected || !dialog.open) return;
        if (dialog.shellLauncher?.hasAttribute('data-search-renew') && !verified) return;
        await load(endpoint, null, verified ? 'Вход не подтверждён. Попробуйте ещё раз.' : status.textContent, verified === true);
    }

    async function load(url = endpoint, body = null, notice = null, verifiedVK = false, providerReturn = false) {
        if (pending) return;
        // A new request invalidates the preceding tile projection.
        dialog.shellLauncher?.closest('.settings-connector-card')?.dispatchEvent(
            new CustomEvent('settings:connector-projection', {bubbles: true, detail: {tile: null}}));
        const request = new AbortController();
        pending = request;
        returning.hidden = true;
        progress.hidden = !(body || providerReturn || verifiedVK);
        progress.querySelector('[data-connect-message]').textContent = body ? 'Отправляем данные…' :
            providerReturn || verifiedVK ? 'Проверяем доступ…' : 'Загружаем…';
        const delayed = progress.hidden ? setTimeout(() => {
            if (pending === request && dialog.open) progress.hidden = false;
        }, 300) : undefined;
        content.setAttribute('aria-busy', 'true');
        content.replaceChildren();
        try {
            const options = {
                credentials: 'same-origin', mode: 'same-origin', cache: 'no-store',
                headers: {'X-Source-Connect': platform, ...(settingsSurface ? {'X-Connector-Surface': 'settings', ...contextHeaders()} : {})},
                signal: AbortSignal.any([request.signal, AbortSignal.timeout(45000)]),
            };
            // Only Telegram returns an attempt-specific URL. Other saves point
            // back to Settings, so request the original card again explicitly.
            let response = await fetch(url, {
                ...options, method: body ? 'POST' : 'GET', body,
                redirect: body && platform !== 'telegram' ? 'manual' : 'follow',
            });
            if (response.type === 'opaqueredirect') response = await fetch(endpoint, options);
            else if (settingsSurface && platform === 'yandex_disk' && body && [403, 409].includes(response.status)) {
                notice = 'Изменения не сохранены. Проверьте актуальные папки и права доступа.';
                response = await fetch(endpoint, options);
            }
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (request !== pending || !dialog.open) return;
            // Only mount a server-rendered step for this service. A sign-in page
            // or an unrelated redirect must never replace the dialog.
            const step = fragment.body.firstElementChild;
            if (step?.dataset.connectorPlatform !== platform) throw new Error();
            const card = dialog.shellLauncher?.closest('.settings-connector-card');
            const attention = card?.hasAttribute('data-connector-attention');
            if (step.dataset.serviceState === 'connected' &&
                ((!response.ok && (settingsSurface || attention)) ||
                 (!settingsSurface && attention && platform === 'vk' && notice !== null && !verifiedVK))) {
                throw new Error();
            }
            const unconfirmedReturn = settingsSurface && (settingsReturn?.length || (notice && !verifiedVK));
            if (unconfirmedReturn) {
                step.querySelector('.source-connect-success')?.remove();
                if (platform === 'vk') step.querySelector('.connector-summary')?.remove();
                const retry = step.querySelector('template[data-vk-retry]');
                if (retry) retry.replaceWith(retry.content);
            }
            syncIndicator(step);
            if (card) {
                // Settings also has advanced forms. Keep each label bound to its own dialog input.
                for (const field of step.querySelectorAll('[id]')) {
                    if (!document.getElementById(field.id)) continue;
                    const old = field.id;
                    field.id = 'dialog-' + old;
                    for (const label of step.querySelectorAll('[for], [aria-describedby], [aria-controls]')) {
                        for (const attr of ['for', 'aria-describedby', 'aria-controls']) {
                            if (label.getAttribute(attr) === old) label.setAttribute(attr, field.id);
                        }
                    }
                }
                const mail = card.hasAttribute('data-mail-card');
                const state = response.ok && !unconfirmedReturn && (!notice || verifiedVK) && validState.has(step.dataset.serviceState)
                    ? step.dataset.serviceState : undefined;
                const verified = state === 'connected';
                if (settingsSurface && platform === 'google_drive') {
                    // An expired grant can produce both an error notice and a fresh renewal tile.
                    const tile = response.ok ? step.querySelector('template[data-settings-drive-projection]')?.content.firstElementChild : null;
                    card.dispatchEvent(new CustomEvent('settings:connector-projection', {bubbles: true, detail: {tile}}));
                } else if (mail || (settingsSurface && platform === 'vk')) {
                    // A background renewal can succeed or fail between two reads.
                    // Never apply a stale previous connection after a cancelled login.
                    const selector = mail ? 'template[data-settings-mail-projection]' : 'template[data-settings-vk-projection]';
                    const tile = (mail ? response.ok : state) ? step.querySelector(selector)?.content.firstElementChild : null;
                    card.dispatchEvent(new CustomEvent('settings:connector-projection', {bubbles: true, detail: {tile}}));
                } else if (settingsSurface && (body || verifiedVK || providerReturn || (attention && verified))) {
                    card.dispatchEvent(new CustomEvent('settings:connector-status', {bubbles: true, detail: {verified, state}}));
                }
                if (!settingsSurface && verified && !mail) {
                    const status = document.createElement('span');
                    status.className = 'settings-connector-pill settings-connector-pill--ok';
                    status.textContent = platform === 'telegram' ? 'Доступ разрешён' : 'Подключено';
                    card.querySelector('.settings-connector-badge-wrap')?.replaceChildren(status);
                    card.dataset.connectionAction = 'Проверить';
                    if (!attention && platform !== 'telegram') dialog.shellLauncher.textContent = 'Проверить подключение';
                }
                if (!settingsSurface && attention && !mail) {
                    card.dispatchEvent(new CustomEvent('settings:connector-status', {bubbles: true, detail: {verified}}));
                }
            }
            const todayRow = dialog.shellLauncher?.closest('.today-connection-row');
            if (todayRow && platform !== 'vk' && step.dataset.serviceState === 'connected') {
                todayRow.classList.add('is-reconnected');
                const meta = todayRow.querySelector('.today-row-meta');
                if (meta) meta.textContent = 'Подключение восстановлено.';
                dialog.shellLauncher.disabled = true;
                dialog.shellLauncher.setAttribute('aria-disabled', 'true');
                const btnLabel = dialog.shellLauncher.querySelector('span');
                if (btnLabel) btnLabel.textContent = 'Подключено';
            }
            if (platform === 'max' && response.ok && body) {
                const row = step.querySelector('[data-connected-source]')?.content.firstElementChild;
                dialog.shellLauncher?.dispatchEvent(new CustomEvent('max:connection', {
                    bubbles: true, detail: {row, disabled: body.has('disable_id') ? body.get('chat_id') : null},
                }));
            }
            if (platform === 'vk' && step.dataset.serviceState === 'connected' && response.ok && (!notice || verifiedVK)) {
                document.dispatchEvent(new CustomEvent('source:connected', {detail: {sourceId: null}}));
            }
            if (notice && (!verifiedVK || step.dataset.serviceState !== 'connected' || !response.ok)) {
                const error = document.createElement('p');
                error.setAttribute('role', 'alert');
                error.textContent = notice;
                step.prepend(error);
            }
            if (settingsSurface && settingsReturn?.length) {
                step.prepend(...settingsReturn);
                settingsReturn = null;
            }
            if ((verifiedVK || (providerReturn && !notice)) && response.ok && step.dataset.serviceState === 'connected') {
                step.classList.add('connector-just-verified');
            }
            content.replaceChildren(step);
            content.dispatchEvent(new CustomEvent('shell:popover-mount', {bubbles:true}));
            const itemKey = dialog.shellLauncher?.dataset.todayPersonalVkOpen;
            if (itemKey && verifiedVK && platform === 'vk' && response.ok && step.dataset.serviceState === 'connected') {
                document.dispatchEvent(new CustomEvent('today:vk-verified', {detail: {itemKey}}));
            }
        } catch {
            if (request !== pending || !dialog.open) return;
            dialog.shellLauncher?.closest('.settings-connector-card')?.dispatchEvent(
                new CustomEvent('settings:connector-projection', {bubbles: true, detail: {tile: null}}));
            dialog.shellLauncher?.closest('[data-connector-attention]')?.dispatchEvent(
                new CustomEvent('settings:connector-status', {bubbles: true, detail: {verified: false}}));
            content.textContent = notice || (body
                ? 'Результат не подтверждён. Проверьте состояние подключения перед повторной отправкой.'
                : 'Сервис недоступен. Проверьте права и обновите страницу.');
        } finally {
            clearTimeout(delayed);
            if (request === pending) {
                pending = null;
                progress.hidden = true;
                content.removeAttribute('aria-busy');
                content.focus({preventScroll:true});
            }
        }
    }

    dialog.addEventListener('app:shell-dialog-open', () => {
        stopWaiting?.();
        pending?.abort();
        pending = null;
        platform = restoredPlatform || dialog.shellLauncher?.dataset.sourceConnect;
        if (!platform) return;
        const settingsCard = dialog.shellLauncher?.closest('[data-connectors] .settings-connector-card');
        settingsSurface = Boolean(settingsCard && ['/web/settings', '/settings'].includes(location.pathname));
        dialog.classList.toggle('source-connect-dialog--settings', settingsSurface);
        settingsReturn = null;
        if (settingsCard && settingsSurface && location.hash === '#' + settingsCard.id) {
            const output = document.querySelector('template[data-settings-connector-return]');
            if (output) {
                settingsReturn = [...output.content.children];
                output.remove();
            }
        }
        const service = [...launchers()].find(button => button.dataset.sourceConnect === platform);
        dialog.querySelector('h2').textContent = service?.querySelector('[data-service-title]')?.textContent ||
            dialog.shellLauncher?.closest('.settings-connector-card')?.querySelector('.settings-connector-title')?.textContent ||
            dialog.shellLauncher?.dataset.connectTitle || (platform === 'vk' ? 'ВКонтакте' : 'Подключение сервиса');
        const wantsRenew = Boolean(
            dialog.shellLauncher?.querySelector('[data-service-state="renew"]') ||
            dialog.shellLauncher?.dataset.serviceState === 'renew'
        );
        if (!settingsSurface && !restoredPlatform && platform === 'vk' && wantsRenew) {
            authorizeVK();
        } else load();
    });
    dialog.addEventListener('close', () => {
        if (dialog.open) return;
        stopWaiting?.();
        pending?.abort();
        pending = null;
        content.replaceChildren();
    });
    dialog.addEventListener('change', event => {
        const field = event.target.closest('[data-disk-access] [data-popover-value]');
        if (field && field.value !== field.form.dataset.diskAccess) {
            const consent = [field.value, field.form.dataset.diskAccess].includes('read_write');
            field.form.toggleAttribute('data-connect-navigate', consent);
            field.form.requestSubmit();
        }
    });
    document.addEventListener('change', async event => {
        const field = event.target.closest('[data-calendar-access] [data-popover-value]');
        if (!field) return;
        const form = field.form;
        const current = form.dataset.calendarAccess;
        const mode = field.value;
        if (mode === current) return;

        // Let the shell finish painting its selection. The row reflects server
        // state until OAuth completes, including when the user cancels.
        await Promise.resolve();
        const picker = field.closest('[data-popover-select]');
        field.value = current;
        for (const option of picker.querySelectorAll('[data-popover-option]')) {
            const selected = option.dataset.popoverOption === current;
            if (option.hasAttribute('aria-checked')) option.setAttribute('aria-checked', String(selected));
            else option.setAttribute('aria-selected', String(selected));
            if (selected) {
                picker.querySelector('[data-popover-label]').textContent =
                    option.querySelector('[data-popover-option-label]').textContent;
            }
        }
        const consent = form.elements.namedItem('write_consent');
        if (mode === 'read_write') {
            if (!consent || !await window.uiConfirm?.({
                title: 'Разрешить запись в календарь?',
                message: 'Приложение сможет создавать и изменять события этого календаря после вашего подтверждения в задаче.',
                label: 'Разрешить запись',
            })) return;
        }
        if (!form.isConnected) return;
        const access = form.elements.namedItem('access_mode');
        access.value = mode;
        if (consent) consent.disabled = mode !== 'read_write';
        form.requestSubmit();
        access.value = current;
        if (consent) consent.disabled = true;
    });
    dialog.addEventListener('submit', event => {
        const form = event.target;
        // Native Settings navigation preserves the provider's authenticated redirect.
        // OAuth callbacks and folder pickers return to a named Settings dialog.
        if ((settingsSurface && form.matches('[data-connect-navigate]')) ||
            (calendarServices.has(platform) && form.matches('[data-connect-external]'))) {
            if (event.defaultPrevented || stopWaiting || pending || startPopup(form, event.submitter)) {
                event.preventDefault();
                return;
            }
            if (settingsSurface) return;
        }
        if (form.matches('[data-connect-external]')) {
            returning.hidden = false;
            // Native OAuth and isolated cloud folder pickers run in their own
            // browsing context. Clear the local secret once the browser posts.
            setTimeout(() => {
                form.reset();
                if (content.contains(form)) content.replaceChildren();
            }, 0);
            return;
        }
        event.preventDefault();
        const action = event.submitter?.hasAttribute('formaction') ? event.submitter.formAction : form.action;
        load(action, new URLSearchParams(new FormData(form, event.submitter)));
    });
    dialog.addEventListener('drive:refresh', event => {
        if (['google_drive', 'yandex_disk'].includes(platform) && settingsSurface && dialog.open && content.contains(event.target)) {
            load(endpoint, null, event.detail?.notice || null, false, true);
        }
    });
    // Re-read only after an explicit cloud handoff. Other focus changes must
    // leave the current form (including any unsaved credentials) untouched.
    window.addEventListener('focus', () => {
        if (dialog.open && !returning.hidden && !content.childElementCount) load();
    });
    dialog.addEventListener('click', event => {
        if (event.target.closest('[data-connect-refresh]')) load();
        if (event.target.closest('[data-vk-connect]')) {
            event.preventDefault();
            authorizeVK();
        }
        const status = event.target.closest('a[href^="/web/settings/telegram-accounts/workspace/login/"]');
        if (status) {
            event.preventDefault();
            load(status.href);
        }
    });
    document.addEventListener('source:connected', async event => {
        if (!event.detail.sourceId) return;
        try {
            const response = await fetch(endpoint, {
                mode: 'same-origin', cache: 'no-store', redirect: 'error', headers: {'X-Source-Connect': 'vk'},
            });
            const step = new DOMParser().parseFromString(await response.text(), 'text/html').body.firstElementChild;
            if (step?.dataset.connectorPlatform === 'vk') syncIndicator(step);
        } catch { /* The next opening fetches current status again. */ }
    });
    document.addEventListener('DOMContentLoaded', () => {
        syncStarterPanel();
        if (!dialog.dataset.connectReturning) restoreSource();
    }, {once: true});

    function restoreSource() {
        // Restore on Sources once, even when the now-connected launcher was filtered out.
        // The hash is a UI hint only: load() still reads the authenticated connector card.
        if (!['/web/sources', '/sources'].includes(location.pathname) ||
            !location.hash.startsWith('#connect-') || dialog.open) return;
        const target = location.hash.slice('#connect-'.length);
        if (!['vk', 'yandex_disk', 'mailru_cloud'].includes(target) && !calendarServices.has(target)) return;
        history.replaceState(history.state, '', location.pathname + location.search);
        restoredPlatform = target;
        dialog.shellLauncher = document.getElementById('page-content');
        dialog.showModal();
        dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', {detail: {dialog}, bubbles: true, composed: true}));
        restoredPlatform = undefined;
    }
})();
