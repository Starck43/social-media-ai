(() => {
    'use strict';
    const callback = document.currentScript?.dataset;
    if (callback?.channel) {
        // Same-origin wake-up only. VK never gets a reference to the editor.
        const channel = new BroadcastChannel(callback.channel);
        channel.postMessage(callback.result);
        channel.close();
        window.close();
        return;
    }

    const options = () => ({
        credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.timeout(20000),
    });
    const cancelled = 'Вход отменён. Можно попробовать ещё раз.';
    const failed = 'Не удалось подтвердить подключение VK. Попробуйте ещё раз.';

    const messages = new Map([
        ['cancel', cancelled],
        ['expired', 'Ссылка для входа в VK устарела или уже использована. Начните вход заново.'],
        ['incomplete', 'VK не завершил вход. Откройте окно входа заново.'],
        ['configuration', 'Проверьте настройки приложения VK у администратора.'],
        ['missing_token', 'VK не вернул ключ доступа. Начните вход заново.'],
        ['authorization_error', 'VK отклонил запрос ключа. Проверьте доступ приложения.'],
        ['provider_error', 'VK отклонил запрос ключа. Повторите вход.'],
        ['rate_limited', 'Слишком много запросов к VK. Повторите вход позже.'],
        ['provider_unavailable', 'VK временно недоступен. Повторите вход позже.'],
        ['connection_error', 'Нет связи с VK. Повторите вход позже.'],
        ['timeout', 'VK не ответил вовремя. Повторите вход позже.'],
    ]);

    function waitForReturn(popup, name, block, url) {
        const channel = new BroadcastChannel(name);
        return new Promise(resolve => {
            const finish = outcome => {
                clearInterval(timer);
                channel.close();
                resolve(outcome);
            };
            channel.onmessage = event => finish(event.data);
            const deadline = Date.now() + 600000;
            let closedSince;
            const timer = setInterval(() => {
                if (!block.isConnected || Date.now() >= deadline) return finish('error');
                // Allow the queued callback message to arrive after window.close().
                if (popup.closed && document.hasFocus()) {
                    closedSince ??= Date.now();
                    if (Date.now() - closedSince > 800) finish('cancel');
                }
            }, 300);
            popup.location.replace(url);
        });
    }

    async function verify(block) {
        const id = block.dataset.sourceConnection;
        const response = await fetch('/web/sources/' + id + '/dialog', options());
        if (!response.ok) throw new Error();
        const fragment = new DOMParser().parseFromString(await response.text(), 'text/html');
        const updated = fragment.querySelector('[data-source-connection]');
        if (!block.isConnected || updated?.dataset.sourceConnection !== id ||
            !updated.dataset.vkOwner || updated.dataset.vkOwner !== block.dataset.vkOwner ||
            updated.dataset.connectionState !== 'connected') throw new Error();

        // Leave the mounted form, dirty snapshot, wizard and catalog filters untouched.
        const note = block.closest('#source-detail-body').querySelector('.source-note');
        const newNote = fragment.querySelector('.source-note');
        if (newNote) note?.replaceWith(newNote);
        else note?.remove();
        updated.hidden = false;
        block.replaceWith(updated);
        const result = updated.querySelector('[data-vk-result]');
        result.hidden = false;
        result.textContent = 'Подключение VK подтверждено.';
        result.focus({preventScroll: true});
        document.dispatchEvent(new CustomEvent('source:connected', {detail: {sourceId: id}}));
    }

    // Shared by a saved source (owner checked by the server) and the viewer's personal panel.
    window.authorizeSourceVK = async (url, block, result, context = {}) => {
        const popup = window.open('about:blank', '_blank');
        if (!popup) {
            result.textContent = 'Разрешите всплывающие окна и повторите вход в VK.';
            return;
        }
        popup.opener = null;
        result.textContent = 'Ожидаем входа в VK в новом окне…';
        try {
            const response = await fetch(url, {...options(), headers: {'X-Source-Reconnect': '1', ...context}});
            const launch = await response.json();
            if (!response.ok || !launch.channel || !launch.authorize_url) {
                popup.close();
                if (launch.error === 'context_changed') {
                    result.textContent = 'Аккаунт или пространство изменились. Обновите страницу.';
                    window.dispatchEvent(new CustomEvent('app:context-changed'));
                    return;
                }
                result.textContent = launch.error === 'plan_denied' ? 'Подключение VK недоступно на вашем тарифе.'
                    : launch.error === 'source_unavailable' ? 'Проверьте владельца токена и доступ к источнику.'
                    : 'Не удалось начать вход в VK. Повторите позже.';
                return;
            }
            if (popup.closed) {
                result.textContent = cancelled;
                return;
            }
            const outcome = await waitForReturn(popup, launch.channel, block, launch.authorize_url);
            if (outcome !== 'check') {
                result.textContent = messages.get(outcome) || failed;
                return;
            }
            result.textContent = 'Проверяем подключение VK…';
            return true;
        } catch {
            popup.close();
            result.textContent = failed;
        }
    };

    document.addEventListener('click', async event => {
        const link = event.target.closest('[data-vk-reconnect]');
        if (!link) return;
        event.preventDefault();
        if (link.getAttribute('aria-disabled') === 'true') return;
        const block = link.closest('[data-source-connection]');
        const result = block.querySelector('[data-vk-result]');
        result.hidden = false;
        link.setAttribute('aria-disabled', 'true');
        try {
            if (await window.authorizeSourceVK(link.href, block, result)) {
                try {
                    await verify(block);
                } catch {
                    result.textContent = 'Не удалось проверить статус источника после входа в VK. Обновите страницу.';
                }
            }
        } catch {
            result.textContent = failed;
        } finally {
            link.removeAttribute('aria-disabled');
        }
    });
})();
