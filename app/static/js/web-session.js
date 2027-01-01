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

    // A returning OAuth popup notifies its parent before the full page becomes visible.
    // Reveal the normal fallback if the parent closed or the handshake failed.
    if (['#connect-yandex_calendar', '#conn-ws-yandex_calendar'].includes(location.hash)) {
        try {
            const ticket = JSON.parse(sessionStorage.getItem('settings.connection.return'));
            if (ticket?.platform === 'yandex_calendar' && ticket.until > Date.now()) {
                document.documentElement.hidden = true;
                setTimeout(() => { document.documentElement.hidden = false; }, 3000);
            }
        } catch { /* Storage blocked: keep the normal return visible. */ }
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
