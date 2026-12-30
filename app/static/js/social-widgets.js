(() => {
    'use strict';
    const origin = location.origin;
    const widgetOrigin = document.currentScript.dataset.widgetOrigin;
    if (!widgetOrigin || new URL(widgetOrigin).hostname === location.hostname) return;
    const forms = document.querySelectorAll('form[data-social-widget]');
    const alternate = document.createElement('button');
    alternate.hidden = true;
    const dark = () => document.documentElement.classList.contains('dark');

    function submitGoogle(form, state, credential) {
        const post = document.createElement('form');
        post.method = 'post';
        post.action = '/web/auth/oauth/google/credential';
        const values = {_csrf: form.elements._csrf.value, state, credential};
        for (const [name, value] of Object.entries(values)) {
            const input = document.createElement('input');
            Object.assign(input, {type: 'hidden', name, value});
            post.append(input);
        }
        document.body.append(post);
        post.submit();
        post.remove();
    }

    function mount(form, config, mode) {
        const fallback = form.querySelector('button');
        const compact = mode === 'link';
        const frame = document.createElement('iframe');
        frame.title = 'Вход через ' + (config.provider_id === 'google' ? 'Google' : 'Яндекс ID');
        frame.height = config.provider_id === 'google' ? '40' : '44';
        frame.width = compact ? frame.height : '100%';
        frame.style.cssText = 'display:block;border:0;height:0;visibility:hidden;max-width:100%';
        frame.referrerPolicy = 'no-referrer';
        frame.sandbox = 'allow-scripts allow-same-origin allow-popups allow-popups-to-escape-sandbox';
        frame.allow = 'identity-credentials-get';
        const channel = config.provider_id === 'yandex' && 'BroadcastChannel' in window
            ? new BroadcastChannel('social-' + config.state) : null;
        const listeners = new AbortController();
        let timeout;
        const expiry = setTimeout(reset, 270000);
        let frameDark = dark();
        const theme = new MutationObserver(() => {
            if (frameDark === dark()) return;
            frameDark = dark();
            fallback.hidden = false;
            frame.style.visibility = 'hidden';
            frame.style.height = '0';
            load();
        });
        theme.observe(document.documentElement, {attributes: true, attributeFilter: ['class']});
        function reset() {
            listeners.abort();
            clearTimeout(timeout);
            clearTimeout(expiry);
            theme.disconnect();
            channel?.close();
            frame.remove();
            fallback.hidden = false;
            if (![...forms].some(item => item.querySelector('button').hidden)) alternate.hidden = true;
        }
        function complete(data) {
            if (config.provider_id !== 'yandex') return;
            if (data?.type !== 'yandex-complete' || data.state !== config.state) return;
            const url = new URL(data.target, origin);
            if (url.origin !== origin) return;
            channel?.postMessage('received');
            reset();
            location.assign(url.href);
        }
        if (channel) channel.onmessage = event => complete(event.data);
        window.addEventListener('message', event => {
            const data = event.data;
            if (event.origin === origin && data?.type === 'yandex-complete') return complete(data);
            if (event.origin !== widgetOrigin || event.source !== frame.contentWindow) return;
            if (data?.type === 'rendered') {
                clearTimeout(timeout);
                frame.style.cssText = 'display:block;border:0;max-width:100%';
                fallback.hidden = !compact;
                if (!compact) alternate.hidden = false;
            } else if (data?.type === 'unavailable') {
                reset();
            } else if (data?.type === 'google-credential' && config.provider_id === 'google'
                    && typeof data.credential === 'string' && data.credential.length <= 8192) {
                reset();
                submitGoogle(form, config.state, data.credential);
            }
        }, {signal: listeners.signal});
        function load() {
            clearTimeout(timeout);
            timeout = setTimeout(reset, 12000);
            frame.onload = () => frame.contentWindow.postMessage(
                {type: 'init', config, dark: frameDark, compact, mode}, widgetOrigin
            );
            frame.src = widgetOrigin + '/web/auth/widget-frame';
        }
        load();
        fallback.before(frame);
        return reset;
    }

    // Serialize setup so the first response can establish the browser binding.
    async function setup() {
        const resets = [];
        for (const form of forms) {
            const provider = form.dataset.socialWidget;
            const fields = new FormData(form);
            const mode = fields.get('mode') || 'reauth';
            fields.set('mode', mode);
            try {
                const response = await fetch('/web/auth/oauth/' + provider + '/widget', {
                    method: 'POST', body: fields, redirect: 'error', signal: AbortSignal.timeout(5000)
                });
                if (!response.ok) continue;
                const config = await response.json();
                if (config.provider_id === provider && config.state) resets.push(mount(form, config, mode));
            } catch {
                // The original POST form works without JavaScript and without either SDK.
            }
        }
        const first = forms[0];
        if (!resets.length || !first || first.elements.mode?.value === 'link') return;
        alternate.type = 'button';
        alternate.className = 'w-full text-xs ui-muted';
        alternate.textContent = 'Открыть вход на сайте сервиса';
        alternate.onclick = () => {
            resets.forEach(reset => reset());
            alternate.remove();
            first.querySelector('button').focus();
        };
        forms[forms.length - 1].after(alternate);
    }
    setup();
})();
