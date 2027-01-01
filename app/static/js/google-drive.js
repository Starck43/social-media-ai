/* My Drive metadata is fetched only after an explicit folder action. */
(() => {
    'use strict';
    const dialog = document.getElementById('source-connect-dialog');
    if (!dialog) return;
    let active;
    const stop = () => {
        active?.abort();
        active = null;
    };
    dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
    window.addEventListener('app:context-changed', () => {
        stop();
        dialog.querySelector('[data-drive-panel]')?.remove();
    });
    dialog.addEventListener('shell:popover-mount', event => {
        stop();
        const panel = event.target.querySelector('[data-drive-panel]');
        if (!panel || !dialog.open) return;
        const abort = active = new AbortController();
        const {user, workspace, csrf, revision} = panel.dataset;
        const live = () => active === abort && dialog.open && dialog.contains(panel) &&
            dialog.dataset.connectorUser === user && dialog.dataset.connectorWorkspace === workspace;
        const el = key => panel.querySelector('[data-drive-' + key + ']');
        const notice = el('notice');
        const selected = new Set([...panel.querySelectorAll('[data-drive-id]')].map(row => row.dataset.driveId));
        let path = [], next = '', changed = false, busy = false, launcher;
        const refresh = (message = '') => panel.dispatchEvent(
            new CustomEvent('drive:refresh', {bubbles: true, detail: {notice: message}})
        );

        async function run(action, fields, callback) {
            if (busy || !live()) return;
            busy = true;
            panel.setAttribute('aria-busy', 'true');
            notice.textContent = action === 'browse' ? 'Загружаем папки…' : 'Сохраняем…';
            try {
                const response = await fetch('/web/settings/oauth/google_drive/' + action, {
                    method: 'POST', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
                    cache: 'no-store', signal: AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]),
                    body: new URLSearchParams({_csrf: csrf, actor_id: user, tenant_id: workspace, revision, ...fields}),
                    headers: {Accept: 'application/json', 'X-App-Workspace': workspace, 'X-App-User': user},
                });
                const data = await response.json();
                if (!live()) return;
                if (!response.ok) {
                    const message = data.error?.message || 'Не удалось обновить подключение.';
                    if (data.error?.code?.startsWith('oauth_')) refresh(message);
                    else notice.textContent = message;
                    return;
                }
                notice.textContent = '';
                callback(data);
            } catch {
                if (live()) notice.textContent = 'Не удалось обновить папки. Откройте подключение заново.';
            } finally {
                busy = false;
                panel.removeAttribute('aria-busy');
            }
        }

        function option(folder) {
            const row = el('option').content.firstElementChild.cloneNode(true);
            row.querySelector('bdi').textContent = folder.name;
            const open = row.querySelector('[data-drive-open]');
            const choose = row.querySelector('[data-drive-select]');
            open.title = 'Открыть папку';
            open.onclick = () => browse([...path, folder]);
            choose.setAttribute('aria-label', 'Выбрать папку «' + folder.name + '»');
            const mark = () => {
                choose.textContent = 'Выбрана';
                choose.setAttribute('aria-label', 'Выбрана папка «' + folder.name + '»');
                choose.disabled = true;
            };
            if (selected.has(folder.id)) mark();
            choose.onclick = () => run('select', {folder_id: folder.id}, () => {
                changed = true;
                selected.add(folder.id);
                mark();
                open.focus({preventScroll: true});
                notice.textContent = 'Папка добавлена.';
            });
            return row;
        }

        function browse(target, token = '') {
            const fields = {};
            if (target.length) fields.parent_id = target.at(-1).id;
            if (token) fields.page_token = token;
            run('browse', fields, data => {
                path = target;
                next = data.next_page_token;
                el('home').hidden = true;
                el('picker').hidden = false;
                el('current').textContent = path.at(-1)?.name || 'Мой диск';
                el('up').disabled = !path.length;
                el('more').hidden = !next;
                const list = el('list');
                if (!token) list.replaceChildren();
                const rows = data.folders.map(option);
                list.append(...rows);
                if (!list.children.length) notice.textContent = next ? 'Есть следующая страница.' : 'Вложенных папок нет.';
                const focus = token && rows.length ? rows[0].querySelector('button') : el('current');
                focus.focus();
            });
        }

        panel.addEventListener('click', async event => {
            const button = event.target.closest('button');
            if (!button || busy || !live()) return;
            if (button.matches('[data-drive-browse]')) {
                launcher = button;
                browse(JSON.parse(button.dataset.path || '[]'));
            } else if (button.matches('[data-drive-up]')) browse(path.slice(0, -1));
            else if (button.matches('[data-drive-more]') && next) browse(path, next);
            else if (button.matches('[data-drive-done]')) {
                if (changed) return refresh();
                el('picker').hidden = true;
                el('home').hidden = false;
                notice.textContent = '';
                launcher.focus();
            } else if (button.matches('[data-drive-remove], [data-drive-disconnect]')) {
                const folder = button.closest('[data-drive-id]');
                const accepted = await window.uiConfirm?.({
                    title: folder ? 'Отключить папку?' : 'Отключить Google Диск?',
                    message: folder
                        ? 'Папка «' + folder.querySelector('bdi').textContent + '» исчезнет из списка. Файлы останутся на Диске.'
                        : 'Приложение забудет доступ и выбранные папки в этом пространстве. Файлы останутся на Диске.',
                    label: 'Отключить',
                });
                if (!accepted || !live()) return;
                run(folder ? 'remove' : 'disconnect', folder ? {folder_id: folder.dataset.driveId} : {}, () => refresh());
            }
        });
    });
})();
