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
        const selected = new Map([...panel.querySelectorAll('[data-drive-id]')].map(row => [row.dataset.driveId, row.dataset.access]));
        const existingYandex = new Map();
        const yandexDrafts = new Map();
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

        const pickerModes = {none: '', list: 'Названия', read: 'Чтение', read_write: 'Чтение + .txt'};

        function updatePicker() {
            const count = el('count');
            count.textContent = selected.size ? 'Выбрано папок: ' + selected.size : 'Папки не выбраны';
            count.dataset.selected = String(selected.size > 0);
            if (yandex) {
                el('submit').hidden = !yandexDrafts.size;
                el('done').hidden = !!yandexDrafts.size;
            }
            for (const row of el('list').querySelectorAll('[data-picker-id]')) {
                const id = row.dataset.pickerId;
                const existing = existingYandex.get(id);
                const mode = selected.get(id) || 'none';
                const mark = row.querySelector('[data-drive-select]');
                const overlaps = yandex && [...selected.keys()].some(root => root !== id &&
                    (id.startsWith(root + '/') || root.startsWith(id + '/')));
                mark.checked = selected.has(id);
                mark.disabled = !!existing || overlaps || (mode === 'none' && (yandex ? yandexDrafts.size >= 10 : selected.size >= 50));
                mark.title = existing ? 'Подключённая папка' : overlaps ? 'Уже выбрана родительская или вложенная папка' : '';
                const status = row.querySelector('[data-drive-picker-access]');
                status.textContent = existing
                    ? existing.state !== 'verified' ? 'Нужна проверка' : mode === 'none' ? 'Нет доступа' : mode === 'read_write' ? 'Чтение и запись' : pickerModes[mode] || 'Подключена'
                    : overlaps ? 'Вложение' : pickerModes[mode] || '';
                const manage = row.querySelector('[data-drive-manage-existing]');
                if (manage) manage.hidden = !existing?.id;
                for (const choice of row.querySelectorAll('[data-folder-mode]')) {
                    const value = choice.dataset.folderMode;
                    choice.setAttribute('aria-current', String(value === mode));
                    choice.disabled = mark.disabled || (!yandex && mode === 'none' && (value === 'read' || value === 'read_write'));
                }
            }
        }

        function applyPicker(data) {
            // Read the canonical selection/revision returned by the server; never infer a grant.
            if (!Array.isArray(data.selected_folders)) throw new Error('Invalid folder selection');
            selected.clear();
            for (const folder of data.selected_folders) selected.set(folder.id, folder.access || 'list');
            changed = true;
            updatePicker();
        }

        async function changePickerMode(folder, mode) {
            const previous = selected.get(folder.id) || 'none';
            updatePicker(); // A native checkbox toggles before this handler; wait for the server.
            if (yandex) {
                if (busy || !live() || existingYandex.has(folder.id) || !['none', 'list', 'read'].includes(mode)) return;
                if (mode === 'none') {
                    selected.delete(folder.id);
                    yandexDrafts.delete(folder.id);
                } else {
                    if (!selected.has(folder.id) && (yandexDrafts.size >= 10 ||
                        [...selected.keys()].some(root => folder.id.startsWith(root + '/') || root.startsWith(folder.id + '/')))) return;
                    selected.set(folder.id, mode);
                    yandexDrafts.set(folder.id, mode);
                }
                updatePicker();
                return;
            }
            if (busy || !live() || previous === mode || !Object.hasOwn(pickerModes, mode)) return;
            if (mode === 'none') {
                const accepted = await window.uiConfirm?.({
                    title: 'Отключить папку?',
                    message: 'Доступ к папке «' + folder.name + '» будет отозван. Файлы останутся на Диске.',
                    label: 'Отключить',
                });
                if (!accepted || !live()) return;
                await run('remove', {folder_id: folder.id}, applyPicker);
                return;
            }
            if (previous === 'none') {
                // Selection authorizes only names. Reading (or writing) is a separate operation.
                if (mode !== 'list') return;
                await run('select', {folder_id: folder.id}, applyPicker);
                return;
            }
            if (levels.indexOf(mode) > levels.indexOf(panel.dataset.grantAccess)) {
                const accepted = await window.uiConfirm?.({
                    title: 'Обновить разрешения Google Диска?',
                    message: 'Google может запросить доступ ко всему Диску. Приложение ограничит выбранный режим этой папкой.',
                    label: 'Продолжить в Google',
                });
                if (!accepted || !live() || selected.get(folder.id) !== previous) return;
                const form = el('picker-oauth');
                form.elements.revision.value = revision;
                form.elements.folder_id.value = folder.id;
                form.elements.access.value = mode;
                form.requestSubmit();
                return;
            }
            await run('access', {folder_id: folder.id, access: mode}, applyPicker);
        }

        function option(folder) {
            const row = el('option').content.firstElementChild.cloneNode(true);
            row.dataset.pickerId = folder.id;
            row.querySelector('bdi').textContent = folder.name;
            const open = row.querySelector('[data-drive-open]');
            const choose = row.querySelector('[data-drive-select]');
            open.title = folder.name;
            open.setAttribute('aria-label', 'Открыть папку «' + folder.name + '»');
            open.onclick = () => browse([...path, folder]);
            choose.setAttribute('aria-label', 'Доступ к папке «' + folder.name + '»');
            choose.onchange = () => changePickerMode(folder, choose.checked ? 'list' : 'none');
            const menu = row.querySelector('[data-folder-menu]');
            const name = menu.querySelector('[data-folder-menu-name]');
            name.textContent = name.title = folder.name;
            menu.querySelector('[data-popover-trigger]').setAttribute('aria-label', 'Права папки ' + folder.name);
            menu.querySelector('[role=menu]').setAttribute('aria-label', 'Права папки ' + folder.name);
            if (yandex) {
                const manage = document.createElement('button');
                manage.type = 'button';
                manage.className = 'ui-button ui-button-quiet';
                manage.setAttribute('role', 'menuitem');
                manage.dataset.driveManageExisting = '';
                manage.textContent = 'Настройки папки';
                manage.hidden = true;
                manage.onclick = () => {
                    const mount = existingYandex.get(folder.id);
                    if (!mount?.id || !live()) return;
                    if (yandexDrafts.size) {
                        notice.textContent = 'Сначала подключите новые папки или отмените их выбор.';
                        return;
                    }
                    el('picker').hidden = true;
                    el('home').hidden = false;
                    const saved = [...panel.querySelectorAll('[data-yandex-connection]')].find(row => row.dataset.yandexConnection === String(mount.id));
                    (saved?.querySelector('[data-popover-trigger]') || saved?.querySelector('button, a') || launcher)?.focus();
                };
                menu.querySelector('[role=menu]').append(manage);
            }
            for (const choice of menu.querySelectorAll('[data-folder-mode]')) {
                choice.onclick = () => changePickerMode(folder, choice.dataset.folderMode);
            }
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
                el('current').title = el('current').textContent = path.at(-1)?.name || 'Мой диск';
                el('crumb').textContent = path.length ? ['Мой диск', ...path.slice(0, -1).map(folder => folder.name)].join(' / ') : 'Папки и доступ';
                el('up').hidden = !path.length;
                el('more').hidden = !next;
                const list = el('list');
                if (!token) list.replaceChildren();
                const rows = data.folders.map(option);
                list.append(...rows);
                list.dispatchEvent(new CustomEvent('shell:popover-mount', {bubbles: true}));
                updatePicker();
                if (!list.children.length) notice.textContent = next ? 'Есть следующая страница.' : 'Вложенных папок нет.';
                const focus = token && rows.length ? rows[0].querySelector('[data-drive-open]') : el('current');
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
                    existingYandex.clear();
                    yandexDrafts.clear();
                    const mounts = new Map();
                    for (const mount of JSON.parse(button.dataset.mounts || '[]')) {
                        // Do not attribute controls or access to an ambiguous duplicated path.
                        mounts.set(mount.path, mounts.has(mount.path) ? {path: mount.path} : mount);
                    }
                    for (const root of JSON.parse(button.dataset.roots)) {
                        const mount = mounts.get(root) || {path: root};
                        existingYandex.set(root, mount);
                        selected.set(root, mount.access || 'unknown');
                    }
                }
                browse(JSON.parse(button.dataset.path || '[]'));
            } else if (button.matches('[data-drive-up]')) browse(path.slice(0, -1));
            else if (button.matches('[data-drive-more]') && next) browse(path, next);
            else if (button.matches('[data-drive-submit]') && yandex && yandexDrafts.size) {
                const choices = [...yandexDrafts].map(([path, access]) => ({path, access}));
                await run('save', {choices: JSON.stringify(choices)}, data => {
                    if (data.ok !== true) throw new Error('Invalid folder selection');
                    yandexDrafts.clear();
                    refresh();
                });
            } else if (button.matches('[data-drive-done]')) {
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
