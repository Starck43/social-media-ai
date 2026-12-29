/* Device scans live in this page. The shared dialog only owns the current caller and its search results. */
(() => {
    'use strict';
    const dialog = document.getElementById('browser-folder-dialog');
    if (!dialog) return;
    const content = document.getElementById('browser-folder-content');
    const host = dialog.querySelector('[data-browser-body]');
    const jobs = new Map();
    let current, revoked = false;
    const uuid = /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i;

    function detach() {
        current?.hide();
        current = null;
        host.replaceChildren();
    }
    function open({launcher, task = null, folder = '', insert} = {}) {
        if (revoked || dialog.open || (task !== null && (!Number.isSafeInteger(task) || task < 1)) ||
            (folder && !uuid.test(folder))) return;
        detach();
        if (!jobs.has(task)) {
            const body = content.content.firstElementChild.cloneNode(true);
            const scan = window.BrowserFolderScan(dialog.dataset, task, body, () => {
                if (scan.dispose()) jobs.delete(task);
            });
            jobs.set(task, {body, scan});
        }
        const {body, scan} = jobs.get(task);
        host.replaceChildren(body);
        current = scan;
        dialog.shellLauncher = launcher || document.activeElement;
        dialog.showModal();
        dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', {bubbles: true}));
        scan.show(folder, insert);
    }
    dialog.addEventListener('close', () => { if (!dialog.open) detach(); });
    document.addEventListener('click', event => {
        const launcher = event.target.closest('[data-browser-folder]');
        if (!launcher) return;
        const task = launcher.dataset.browserTask;
        open({launcher, task: task ? Number(task) : null, folder: launcher.dataset.browserFolder});
    });
    window.addEventListener('offline', () => jobs.forEach(({scan}) => scan.interrupt()));
    function reset() {
        jobs.forEach(({scan}) => scan.interrupt(true));
        if (dialog.open) dialog.close();
        detach();
    }
    window.addEventListener('app:context-changed', () => { revoked = true; reset(); });
    window.addEventListener('pagehide', reset);
    window.BrowserFolders = Object.freeze({open});

    // A bookmark may open the dialog. Reading files still requires a separate user action.
    const url = new URL(location.href);
    const target = url.searchParams.get('browser_folder');
    const path = url.pathname.match(/^\/web\/(?:tasks\/(\d+))?$/);
    if (path && (target === 'open' || uuid.test(target))) {
        url.searchParams.delete('browser_folder');
        history.replaceState(history.state, '', url);
        window.addEventListener('DOMContentLoaded', () => {
            open({task: path[1] ? Number(path[1]) : null, folder: target === 'open' ? '' : target});
        });
    }
})();
