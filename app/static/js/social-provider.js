// Each SDK runs in its own document with a narrow resource policy.
(() => {
    'use strict';
    if (parent === window) return;
    const send = (type, credential) => parent.postMessage({type, credential}, location.origin);
    const fail = () => send('unavailable');
    const button = document.getElementById('button');
    function init(event) {
        if (event.origin !== location.origin || event.source !== parent || event.data?.type !== 'init') return;
        window.removeEventListener('message', init);
        const {config, compact, dark, mode} = event.data;
        const google = config.provider_id === 'google';
        const script = document.createElement('script');
        script.src = google ? 'https://accounts.google.com/gsi/client'
            : 'https://yastatic.net/s3/passport-sdk/autofill/v1/sdk-suggest-with-polyfills-latest.js';
        script.onerror = fail;
        // Neither SDK's initialization promise guarantees an embedded button loaded.
        button.addEventListener('load', event => {
            if (event.target.tagName !== 'IFRAME') return;
            // A blocked or unfinished frame can load at zero size.
            const size = new ResizeObserver(entries => {
                const {width, height} = entries[0].contentRect;
                if (width > 0 && height > 0) {
                    size.disconnect();
                    send('rendered');
                }
            });
            size.observe(event.target);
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
                window.YaAuthSuggest.init(config.params, location.origin, {
                    view: 'button', parentId: 'button', buttonTheme: dark ? 'dark' : 'light',
                    buttonView: compact ? 'icon' : 'main', buttonSize: 'm', buttonBorderRadius: 6
                }).then(result => result.handler()).catch(fail);
            }
        };
        document.head.append(script);
    }
    window.addEventListener('message', init);
})();
