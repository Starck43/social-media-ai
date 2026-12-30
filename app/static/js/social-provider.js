// Each SDK runs in its own document with a narrow resource policy.
(() => {
    'use strict';
    const {appOrigin, widgetOrigin} = document.body.dataset;
    if (parent === window || location.origin !== widgetOrigin || widgetOrigin === appOrigin) return;
    const send = (type, credential) => parent.postMessage({type, credential}, appOrigin);
    const fail = () => send('unavailable');
    const button = document.getElementById('button');
    function init(event) {
        if (event.origin !== appOrigin || event.source !== parent || event.data?.type !== 'init') return;
        window.removeEventListener('message', init);
        const {config, compact, dark, mode} = event.data;
        const google = config.provider_id === 'google';
        const script = document.createElement('script');
        script.src = google ? 'https://accounts.google.com/gsi/client'
            : 'https://yastatic.net/s3/passport-sdk/autofill/v1/sdk-suggest-with-polyfills-latest.js';
        script.onerror = fail;
        // Yandex may replace its zero-size personalized iframe with an SDK
        // button, for example on HTTP localhost. Wait for a usable control.
        const size = new ResizeObserver(entries => {
            if (entries.some(({contentRect: r}) => r.width > 0 && r.height > 0)) {
                inserted.disconnect();
                size.disconnect();
                send('rendered');
            }
        });
        const inserted = new MutationObserver(() => {
            if (!google) button.querySelectorAll('button').forEach(control => size.observe(control));
        });
        inserted.observe(button, {childList: true, subtree: true});
        button.addEventListener('load', event => {
            if (event.target.tagName === 'IFRAME') size.observe(event.target);
        }, true);
        script.onload = () => {
            if (google) {
                const id = window.google.accounts.id;
                id.initialize({
                    client_id: config.client_id, nonce: config.nonce, auto_select: false,
                    callback: response => response.credential ? send('google-credential', response.credential) : fail()
                });
                id.renderButton(button, {
                    type: compact ? 'icon' : 'standard', theme: dark ? 'filled_black' : 'outline',
                    size: 'large', text: mode === 'register' ? 'signup_with' : 'signin_with',
                    locale: 'ru', width: Math.min(400, window.innerWidth)
                });
            } else {
                window.YaAuthSuggest.init(config.params, appOrigin, {
                    view: 'button', parentId: 'button', buttonTheme: dark ? 'dark' : 'light',
                    buttonView: compact ? 'icon' : 'main', buttonSize: 'm', buttonBorderRadius: 6
                }).then(result => result.handler()).catch(fail);
            }
        };
        document.head.append(script);
    }
    window.addEventListener('message', init);
})();
