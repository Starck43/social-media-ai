// Notify the initiating tab only after the server has finished the exchange.
// The provider may own the popup's opener. Do not send it any credentials.
(() => {
    'use strict';
    const state = document.body.dataset.state;
    const target = document.querySelector('a').href;
    if (!state || new URL(target).origin !== location.origin) return;
    const result = {type: 'yandex-complete', state, target};
    if (window.opener) window.opener.postMessage(result, location.origin);
    if ('BroadcastChannel' in window) {
        const channel = new BroadcastChannel('social-' + state);
        channel.onmessage = event => {
            if (event.data === 'received') window.close();
        };
        channel.postMessage(result);
    }
})();
