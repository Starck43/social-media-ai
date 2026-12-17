// Only the Web middleware signals expiry. Provider and API 401s have their own recovery.
(() => {
    'use strict';
    let leaving = false;
    function signIn() {
        if (leaving) return;
        leaving = true;
        const target = window.frameElement ? window.parent.location : location;
        target.replace('/login?next=' + encodeURIComponent(target.pathname));
    }

    if (['/login', '/web/login'].includes(location.pathname)) {
        if (window.frameElement) signIn();
        return;
    }

    const original = window.fetch.bind(window);
    window.fetch = async (...args) => {
        const response = await original(...args);
        if (response.url && new URL(response.url).origin === location.origin &&
            ((response.status === 401 && response.headers.get('X-Web-Session') === 'expired') ||
             (response.redirected && ['/login', '/web/login'].includes(new URL(response.url).pathname)))) {
            signIn();
            return new Response(null, {status: 401});
        }
        return response;
    };

    document.addEventListener('htmx:beforeOnLoad', event => {
        const xhr = event.detail.xhr;
        if (xhr.status === 401 && xhr.getResponseHeader('X-Web-Session') === 'expired') {
            event.preventDefault();
            signIn();
        }
    });
})();
