/* Drive data is fetched only after an explicit folder action. */
(() => {
    'use strict';
    const dialog = document.getElementById('source-connect-dialog');
    if (!dialog) return;
    // Retain only signed IDs and draft hashes across folder refreshes in this tab.
    const pendingCreates = new Map();
    let active;
    const stop = () => {
        active?.abort();
        active = null;
    };
    dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
    window.addEventListener('app:context-changed', () => {
        stop();
        pendingCreates.clear();
        dialog.querySelector('[data-drive-panel]')?.remove();
    });
    dialog.addEventListener('shell:popover-mount', event => {
        const panel = event.target.querySelector('[data-drive-panel]');
        if (!panel || !dialog.open) return;
        stop();
        const abort = active = new AbortController();
        const {user, workspace, csrf} = panel.dataset;
        const yandex = panel.hasAttribute('data-yandex-picker');
        let {revision} = panel.dataset;
        let endpoint = '/web/settings/oauth/google_drive/', alternatives = [];
        function useYandexGrant(id, version) {
            endpoint = '/web/settings/yandex-connections/' + id + '/picker/';
            revision = version;
        }
        const live = () => active === abort && dialog.open && dialog.contains(panel) &&
            dialog.dataset.connectorUser === user && dialog.dataset.connectorWorkspace === workspace;
        const el = key => panel.querySelector('[data-drive-' + key + ']');
        const notice = el('notice');
        const selected = new Set([...panel.querySelectorAll('[data-drive-id]')].map(row => row.dataset.driveId));
        let path = [], next = '', changed = false, busy = false, launcher;
        const refresh = (message = '') => panel.dispatchEvent(
            new CustomEvent('drive:refresh', {bubbles: true, detail: {notice: message}})
        );

        async function run(action, fields, callback, onError) {
            if (busy || !live()) return;
            busy = true;
            panel.setAttribute('aria-busy', 'true');
            notice.textContent = ['browse', 'files', 'read'].includes(action) ? 'Загружаем…' : 'Сохраняем…';
            try {
                let response, data;
                while (true) {
                    response = await fetch(endpoint + action, {
                        method: 'POST', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
                        cache: 'no-store', signal: AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]),
                        body: new URLSearchParams({_csrf: csrf, actor_id: user, tenant_id: workspace, revision, ...fields}),
                        headers: {Accept: 'application/json', 'X-App-Workspace': workspace, 'X-App-User': user},
                    });
                    data = await response.json();
                    if (!live()) return;
                    if (!yandex || response.status !== 401 || data.error?.code !== 'oauth_reauth_required' ||
                        !alternatives.length) break;
                    // Each mount goes through fresh server-side guards for this same account group.
                    const other = alternatives.shift();
                    useYandexGrant(other.id, other.revision);
                }
                if (!response.ok) {
                    onError?.(data.error?.code);
                    const message = data.error?.message || 'Не удалось обновить подключение.';
                    if (yandex && data.error?.code === 'oauth_reauth_required') {
                        // The provider can reject a token while the saved mount still looks verified.
                        el('picker').hidden = true;
                        el('home').hidden = false;
                        if (launcher) launcher.hidden = true;
                        const summary = panel.querySelector('.disk-summary strong');
                        if (summary && !panel.querySelector('[data-drive-browse]:not([hidden])')) {
                            summary.textContent = 'Требуется повторный вход';
                        }
                        const login = panel.querySelector('form[action$="/oauth/start"] button');
                        const optional = login?.closest('details');
                        if (optional) {
                            optional.open = true;
                            optional.querySelector('summary').hidden = true;
                        }
                        if (login) {
                            login.textContent = 'Войти заново';
                            login.focus();
                        }
                        notice.textContent = message;
                    } else if (action !== 'access' && data.error?.code?.startsWith('oauth_')) refresh(message);
                    else notice.textContent = message;
                    return;
                }
                notice.textContent = '';
                if (data.revision) revision = data.revision;
                callback?.(data);
                return data;
            } catch {
                if (live()) notice.textContent = action === 'create'
                    ? 'Результат неизвестен. Проверьте папку перед повторной попыткой.'
                    : 'Не удалось обновить папки. Откройте подключение заново.';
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
            else if (yandex && [...selected].some(root => folder.id.startsWith(root + '/') || root.startsWith(folder.id + '/'))) {
                choose.disabled = true;
                choose.textContent = 'Пересечение';
                choose.title = 'Эта папка содержит подключённую папку или входит в неё.';
                choose.setAttribute('aria-label', choose.title);
            }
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
                el('current').textContent = path.at(-1)?.name || (yandex ? 'Яндекс Диск' : 'Мой диск');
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

        const levels = ['list', 'read', 'read_write'];
        panel.addEventListener('change', async event => {
            const field = event.target.closest('[data-drive-access] [data-popover-value]');
            if (!field || !live()) return;
            const row = field.closest('[data-drive-id]');
            const mode = field.value;
            field.value = row.dataset.access;
            if (row.dataset.access === mode) return;
            if (busy) return refresh();
            if (levels.indexOf(mode) > levels.indexOf(panel.dataset.grantAccess)) {
                // The wider provider scope is relevant only when changing access.
                // The existing OAuth consent and account binding remain authoritative.
                const accepted = await window.uiConfirm?.({
                    title: 'Обновить разрешения Google Диска?',
                    message: 'Google может запросить доступ ко всему Диску. В приложении выбранный режим действует только для этой папки.',
                    label: 'Продолжить в Google',
                });
                if (!accepted || !live()) return;
                // Submit from the confirmation gesture through the shared Settings return path.
                field.value = mode;
                field.form.requestSubmit();
                field.value = row.dataset.access;
            } else {
                const data = await run('access', {folder_id: row.dataset.driveId, access: mode});
                if (live()) refresh(data ? '' : notice.textContent);
            }
        });

        const docs = el('documents');
        let currentRow, fileNext, fileTrigger;
        function showDocument(view, title) {
            el('home').hidden = true;
            docs.hidden = false;
            for (const name of ['index', 'editor', 'text']) el(name).hidden = view !== name;
            el('new').hidden = view !== 'index' || currentRow.dataset.access !== 'read_write';
            if (view !== 'text') el('text').textContent = '';
            el('heading').textContent = title;
            el('heading').focus();
        }
        const folderName = () => currentRow.querySelector('bdi').textContent;
        function listTexts(token = '') {
            const fields = {folder_id: currentRow.dataset.driveId};
            if (token) fields.page_token = token;
            return run('files', fields, data => {
                showDocument('index', folderName());
                const list = el('texts');
                if (!token) list.replaceChildren();
                fileNext = data.next_page_token;
                el('next').hidden = !fileNext;
                const canRead = currentRow.dataset.access !== 'list';
                for (const file of data.files) {
                    const row = el('file').content.firstElementChild.cloneNode(true);
                    row.querySelector('bdi').textContent = file.name;
                    const button = row.querySelector('button');
                    button.hidden = !canRead;
                    button.setAttribute('aria-label', 'Открыть «' + file.name + '»');
                    button.onclick = () => run('read', {folder_id: fields.folder_id, file_id: file.id}, result => {
                        fileTrigger = button;
                        el('text').textContent = result.text || 'Файл пуст.';
                        showDocument('text', result.name);
                    });
                    list.append(row);
                }
                el('hint').textContent = !list.children.length && !fileNext
                    ? 'Нет доступных файлов .txt.' : canRead ? '' : 'Чтобы открыть файл, выберите «Чтение» для этой папки.';
            });
        }

        function updateSize() {
            const bytes = new TextEncoder().encode(el('body').value).length;
            const limit = Number(el('body').dataset.limit);
            el('size').textContent = bytes + ' / ' + limit + ' байт';
            el('save').disabled = !el('name').value.trim() || !bytes || bytes > limit;
        }
        el('editor')?.addEventListener('input', updateSize);

        async function createText() {
            const name = el('name').value.trim();
            const fields = {
                folder_id: currentRow.dataset.driveId,
                name: name.endsWith('.txt') ? name : name + '.txt',
                text: el('body').value,
            };
            const editor = el('editor');
            editor.inert = true;
            try {
                // A timed-out upload may already exist even before Drive lists its name.
                // Keep the signed Drive ID for every retry of this submitted draft.
                const encoded = new TextEncoder().encode(JSON.stringify([user, workspace, revision, fields]));
                const key = new Uint8Array(await crypto.subtle.digest('SHA-256', encoded)).join('.');
                if (!live()) return;
                const previous = pendingCreates.get(key);
                const intent = previous
                    ? {name: fields.name, confirmation: previous}
                    : await run('prepare-create', fields);
                if (!intent || !live()) return;
                const accepted = await window.uiConfirm?.({
                    title: 'Создать файл «' + intent.name + '»?',
                    message: 'Папка «' + currentRow.querySelector('.drive-node-name').title + '» на Google Диске. Существующие файлы останутся без изменений.',
                    label: 'Создать файл',
                });
                if (!accepted || !live()) return;
                pendingCreates.set(key, intent.confirmation);
                const result = await run('create', {...fields, confirmation: intent.confirmation}, null, code => {
                    if (code === 'drive_confirmation_required') pendingCreates.delete(key);
                });
                if (!result || !live()) return;
                pendingCreates.delete(key);
                el('name').value = el('body').value = '';
                showDocument('index', folderName());
                const listed = await listTexts();
                if (live()) notice.textContent = 'Файл «' + result.name + '» создан.' + (listed ? '' : ' Обновите список.');
            } finally {
                editor.inert = false;
                if (live() && !editor.hidden) el('save').focus();
            }
        }

        async function documentsBack() {
            if (!el('editor').hidden && (el('name').value || el('body').value)) {
                if (!await window.uiConfirm?.({title: 'Закрыть без сохранения?', message: 'Введённый текст будет потерян.', label: 'Закрыть'}) || !live()) return;
            }
            notice.textContent = '';
            if (!el('index').hidden) {
                docs.hidden = true;
                el('home').hidden = false;
                el('texts').replaceChildren();
                launcher.focus();
            } else {
                el('name').value = el('body').value = '';
                showDocument('index', folderName());
                (fileTrigger || el('new')).focus();
            }
        }

        panel.addEventListener('click', async event => {
            const button = event.target.closest('button');
            if (!button || busy || !live()) return;
            if (button.matches('[data-drive-files]')) {
                currentRow = button.closest('[data-drive-id]');
                launcher = button.closest('[data-connector-menu]')?.querySelector('[data-popover-trigger]') || button;
                listTexts();
            } else if (button.matches('[data-drive-next]') && fileNext) listTexts(fileNext);
            else if (button.matches('[data-drive-new]')) {
                fileTrigger = null;
                showDocument('editor', 'Новый файл · ' + folderName());
                updateSize();
                el('name').focus();
            } else if (button.matches('[data-drive-back]')) await documentsBack();
            else if (button.matches('[data-drive-save]')) await createText();
            else if (button.matches('[data-drive-browse]')) {
                launcher = button.closest('[data-connector-menu]')?.querySelector('[data-popover-trigger]') || button;
                if (yandex) {
                    useYandexGrant(button.dataset.source, button.dataset.revision);
                    alternatives = JSON.parse(button.dataset.alternatives);
                    selected.clear();
                    for (const root of JSON.parse(button.dataset.roots)) selected.add(root);
                }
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
