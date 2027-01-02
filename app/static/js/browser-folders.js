/* Local indexes never enter the progress protocol. Only a reviewed excerpt can leave this page. */
window.BrowserFolderScan = function (page, task, body, onIdle) {
    'use strict';
    const el = key => body.querySelector('[data-bf="' + key + '"]');
    const viewer = {user_id: Number(page.userId), tenant_id: Number(page.tenantId)};
    const endpoint = '/web/browser-folders/';
    const device = window.FolderDeviceGrants;
    const unavailable = 'Нет связи или изменился доступ. Проверьте подключение и обновите страницу.';
    const denied = 'Разрешите чтение папки в браузере и повторите попытку.';
    const grantDenied = 'Доступ к папке отозван или изменился в «Моих подключениях». Выберите разрешённую папку заново.';
    const paused = 'Работа приостановлена. Сохранённые файлы будут использованы при продолжении.';
    const limit = 'Достигнут предел проверки. Выберите папку меньшего размера.';
    const storage = 'Не удалось открыть локальные данные. Проверьте свободное место и разрешения сайта.';
    let db, selected, active, insert;
    let attached = false, scanning = false, invalid = false, canStart = false;
    let version = 0, preparation = 0;
    let unsubscribe;
    const scopedGrants = () => device.forScope(page.userId, page.tenantId, () => !invalid);

    class Notice extends Error {}
    class FolderLimit extends Notice {}
    function notify(text) { el('notice').textContent = text; }
    function problem(error) {
        if (error instanceof Notice) return error.message;
        if (error.name === 'NotAllowedError' || error.name === 'SecurityError') return denied;
        if (error.name === 'NotFoundError' || error.name === 'NotReadableError') {
            return 'Папка или файл недоступны. Проверьте расположение и повторите попытку.';
        }
        return storage;
    }

    function connect() {
        return device.open('browser-folders:' + page.userId + ':' + page.tenantId, db => {
            db.createObjectStore('folders', {keyPath: 'id'});
            db.createObjectStore('files');
        });
    }

    // Folder generation and files share a transaction. A resumed or forgotten folder fences old tabs.
    function transaction(mode, callback) {
        return new Promise((resolve, reject) => {
            const tx = db.transaction(['folders', 'files'], mode);
            let result;
            tx.oncomplete = () => resolve(result?.result);
            tx.onabort = () => reject(tx.error || new Notice(paused));
            result = callback(tx.objectStore('folders'), tx.objectStore('files'), tx);
        });
    }
    function range(id) { return IDBKeyRange.bound([id], [id, []]); }
    function write(run, callback) {
        return transaction('readwrite', (roots, files, tx) => {
            const request = roots.get(run.folder.id);
            request.onsuccess = () => {
                if (active !== run || run.stopped || Date.now() >= run.expires ||
                    request.result?.generation !== run.folder.generation) {
                    tx.abort();
                    return;
                }
                callback(files);
            };
        });
    }

    async function api(action, folder, run) {
        const options = {cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(10000)};
        if (folder) {
            const body = new URLSearchParams({...viewer, _csrf: page.csrf, folder_id: folder.id});
            if (folder.task_id) body.set('task_id', folder.task_id);
            if (run) {
                body.set('lease', run.lease);
                body.set('processed', run.count);
            }
            Object.assign(options, {method: 'POST', body});
        }
        try {
            const response = await fetch(endpoint + action, options);
            if (response.status === 429) throw new FolderLimit('Сохранено 32 папки. Уберите одну, чтобы добавить новую.');
            if (response.status === 409) {
                throw new Notice('Проверка уже запущена или срок сеанса истёк. Проверьте статус через 90 секунд.');
            }
            if (!response.ok) throw new Notice(unavailable);
            return await response.json();
        } catch (error) {
            throw error instanceof Notice ? error : new Notice(unavailable);
        }
    }
    async function status() {
        const data = await api(task ? 'status?task_id=' + task : 'status');
        if (invalid || data.user_id !== viewer.user_id || data.tenant_id !== viewer.tenant_id) throw new Notice(unavailable);
        canStart = data.can_start === true;
        return data.items;
    }
    function clearSearch() {
        version++;
        el('results').replaceChildren();
        el('matches').textContent = '';
        el('query').value = '';
    }
    function busy(value) {
        for (const id of ['choose', 'granted']) el(id).disabled = value || !canStart;
        for (const id of ['reload', 'scan', 'remove']) el(id).disabled = value;
        for (const button of el('folders').children) button.disabled = value;
    }
    function show(folder) {
        clearSearch();
        selected = folder;
        el('folder').hidden = !folder;
        el('search').hidden = folder?.state !== 'complete' || !folder.handle || folder.grantUnavailable;
        if (!folder) return;
        for (const button of el('folders').children) {
            button.setAttribute('aria-pressed', String(button.value === folder.id));
        }
        el('folder-name').textContent = folder.name;
        el('scope').textContent = folder.task_id ? 'Задача №' + folder.task_id : 'Личная папка';
        const labels = {
            complete: 'Индекс готов', paused: 'Приостановлено', running: 'Идёт проверка в другой вкладке'
        };
        el('progress').textContent = labels[folder.state] + ' · Обработано файлов: ' + folder.processed;
        if (folder.state === 'orphan') {
            el('scope').textContent = folder.pending ?
                'До подтверждения запуска папку нельзя забыть. Доступ можно отозвать в настройках сайта.' :
                'Можно удалить сохранённые данные из этого браузера.';
            el('progress').textContent = folder.pending ?
                'Запуск не подтверждён. Проверьте статус или выберите ту же папку ещё раз.' :
                'Запись удалена или доступ к задаче закрыт.';
        } else if (!folder.handle) {
            el('progress').textContent += '. Откройте в том браузере, где выбрали папку, или выберите её заново.';
        }
        if (folder.grantUnavailable) el('progress').textContent = grantDenied;
        el('scan').hidden = !folder.handle || folder.grantUnavailable || folder.state === 'running' || (!canStart && folder.state !== 'paused');
        el('scan').textContent = folder.state === 'complete' ? 'Обновить индекс' : 'Продолжить';
        el('remove').hidden = Boolean(folder.pending);
        el('remove').textContent = folder.handle || folder.state === 'orphan' ? 'Забыть папку' : 'Убрать запись';
    }
    async function refresh(id) {
        busy(true);
        show(null);
        el('folders').replaceChildren();
        const folders = new Map();
        canStart = false;
        notify('');
        try {
            const {rows, local, orphans} = await withRegistry(snapshot);
            for (const row of [...rows, ...orphans]) {
                const item = row.state === 'orphan' ? null :
                    local.find(root => root.id === row.folder_id && root.task_id === row.task_id);
                const missing = row.state === 'orphan' ? 'Недоступная папка' : 'Другой браузер';
                const name = item ? (item.handle.name || 'Локальная папка') : missing + ' · ' + row.folder_id.slice(0, 8);
                const folder = {...row, ...item, id: row.folder_id, name};
                if (folder.grant_ref) {
                    try { await allowed(folder); } catch { folder.grantUnavailable = true; }
                }
                folders.set(folder.id, folder);
                const button = document.createElement('button');
                button.className = 'ui-button';
                button.type = 'button';
                button.value = folder.id;
                button.textContent = name;
                button.onclick = () => { notify(''); show(folder); };
                el('folders').append(button);
            }
            show(id ? folders.get(id) : folders.values().next().value);
            if (!canStart) notify('Новая проверка доступна в задаче «Документы и файлы» с правом редактирования.');
            if (id && !folders.has(id)) notify('Папка недоступна. Проверьте пространство или выберите её заново.');
        } catch (error) {
            notify(problem(error));
        } finally {
            busy(false);
        }
    }

    function check(run) {
        if (invalid || run.stopped || active !== run || Date.now() >= run.expires) throw new Notice(paused);
    }
    async function allowed(folder) {
        if (folder.grant_ref) {
            try {
                const authorized = await scopedGrants().readHandle(folder.grant_ref);
                if (!await device.same(authorized, folder.handle)) throw new Error();
            } catch {
                throw new Notice(grantDenied);
            }
        } else if (await device.query(folder.handle) !== 'granted') throw new Notice(denied);
    }
    function grantChanged(ref) {
        if (active?.folder.grant_ref === ref) stop(grantDenied);
        if (selected?.grant_ref === ref) {
            preparation++;
            selected.grantUnavailable = true;
            show(selected);
            notify(grantDenied);
        }
    }
    async function discover(run, handle, prefix = '', depth = 0) {
        if (depth > 12) throw new Notice(limit);
        for await (const [name, child] of handle.entries()) {
            if (run.folder.grant_ref) await allowed(run.folder);
            check(run);
            run.lastProgress = Date.now();
            if (++run.entries > 5000) throw new Notice(limit);
            if (name.startsWith('.')) continue;
            const path = prefix + name;
            if (child.kind === 'directory') {
                await discover(run, child, path + '/', depth + 1);
            } else if (/\.(txt|md|csv|tsv|json|log|rst)$/i.test(name)) {
                const file = await child.getFile();
                check(run);
                if (file.size > 512 * 1024) {
                    run.skipped++;
                    continue;
                }
                run.bytes += file.size;
                if (run.files.size >= 1000 || run.bytes > 32 * 1024 * 1024) throw new Notice(limit);
                run.files.set(path, file);
            }
            el('progress').textContent = 'Проверяем папку · Найдено файлов: ' + run.files.size;
        }
    }
    async function index(run) {
        const {id, handle} = run.folder;
        await allowed(run.folder);
        check(run);
        await discover(run, handle);
        check(run);
        const keys = await transaction('readonly', (_, files) => files.getAllKeys(range(id)));
        await write(run, files => {
            for (const key of keys) if (!run.files.has(key[1])) files.delete(key);
        });
        const decoder = new TextDecoder('utf-8', {fatal: true});
        for (const [path, file] of run.files) {
            check(run);
            const key = [id, path];
            const cached = await transaction('readonly', (_, files) => files.get(key));
            const {size, lastModified} = file;
            if (cached && cached.size === size && cached.lastModified === lastModified) {
                run.reused++;
                if (cached.text === null) run.skipped++;
            } else {
                await allowed(run.folder);
                check(run);
                const bytes = await file.arrayBuffer();
                if (run.folder.grant_ref) await allowed(run.folder);
                check(run);
                let text = null;
                try {
                    const decoded = decoder.decode(bytes);
                    if (!decoded.includes('\0')) text = decoded;
                } catch { /* Invalid UTF-8 is not searchable. */ }
                if (text === null) run.skipped++;
                await write(run, files => files.put({size, lastModified, text}, key));
            }
            check(run);
            run.count++;
            run.lastProgress = Date.now();
            el('progress').textContent = 'Обработано файлов: ' + run.count + ' из ' + run.files.size +
                ' · Без изменений: ' + run.reused;
        }
        await allowed(run.folder);
        check(run);
    }

    function stop(message) {
        if (!active || active.stopped || active.finishing) return;
        active.stopped = true;
        active.interrupt(new Notice(message));
    }
    async function heartbeat(run) {
        const now = Date.now();
        try {
            check(run);
            if (now - run.lastProgress > 60000) throw new Notice('Папка долго не отвечает. Проверьте доступ и продолжите.');
            await allowed(run.folder);
            check(run);
            const result = await api('heartbeat', run.folder, run);
            if (result.state !== 'running') throw new Notice(paused);
            check(run);
            run.expires = now + 90000;
        } catch (error) {
            if (active === run) stop(problem(error));
        }
    }

    // Serialize only identity changes, never the scan. Every tab may have rendered an older list.
    const changed = 'Запись папки изменилась. Проверьте статус или выберите папку заново.';
    function withRegistry(callback) {
        return navigator.locks.request(db.name, callback);
    }
    async function snapshot() {
        const visible = await status();
        const roots = await transaction('readonly', store => store.getAll());
        const rows = visible.filter(row => row.task_id === task);
        const local = roots.filter(root => root.task_id === task);
        // Personal status covers all authorized tasks. Offer only anonymous, local cleanup for
        // missing task rows. Never include their handles, labels, task IDs or indexes in the view.
        const orphans = roots.filter(root => (root.task_id === task || (task === null && !root.pending)) &&
            !visible.some(row => row.folder_id === root.id)
        ).map(root => ({folder_id: root.id, state: 'orphan', pending: root.pending, generation: root.generation}));
        // A positive observation settles an ambiguous start. A later absence must fence that UUID.
        for (const root of local) {
            if (root.pending && rows.some(row => row.folder_id === root.id && row.task_id === root.task_id)) {
                delete root.pending;
                await transaction('readwrite', store => store.put(root));
            }
        }
        return {rows, local, orphans};
    }
    function checkStart(ticket) {
        if (invalid || ticket !== preparation || !navigator.onLine) throw new Notice(unavailable);
    }
    async function reserve(handle, previous, ticket, grantRef) {
        checkStart(ticket);
        const {rows, local} = await snapshot();
        checkStart(ticket);
        let existing;
        for (const root of local) {
            if (root.task_id !== task || (previous && previous.id !== root.id) ||
                (root.grant_ref || null) !== grantRef) continue;
            const row = rows.find(item => item.folder_id === root.id && item.task_id === task);
            // Only an explicit new pick may retry an unresolved UUID without a visible row.
            if (!row && (previous || !root.pending)) continue;
            const same = await device.same(root.handle, handle);
            checkStart(ticket);
            if (!same) continue;
            if (row?.state === 'running') throw new Notice('Эту папку уже проверяют в другой вкладке.');
            existing = root;
            break;
        }
        if (previous && previous.generation !== existing?.generation) throw new Notice(changed);
        const folder = {id: existing?.id || crypto.randomUUID(), handle, task_id: task, generation: crypto.randomUUID()};
        // Preserve the origin of Settings-selected scans locally. Independent,
        // explicitly picked scans remain separate and never inherit this grant.
        if (grantRef) {
            folder.grant_ref = grantRef;
            await allowed(folder);
            checkStart(ticket);
        }
        // Persist the first handle before start, even if permission was denied or the tab closes.
        if (!existing) {
            await transaction('readwrite', store => store.add({...folder, pending: true}));
            try {
                checkStart(ticket);
            } catch (error) {
                // No start was sent, so this UUID cannot have acquired a server lease.
                await transaction('readwrite', store => store.delete(folder.id));
                throw error;
            }
        }
        const now = Date.now();
        let result;
        try {
            result = await api('start', folder);
            if (result?.state !== 'running' || typeof result.lease !== 'string' ||
                !/^[a-f0-9]{64}$/.test(result.lease)) throw new Notice(unavailable);
        } catch (error) {
            // An absent GET row can race the first POST. Only a definite rejection of that POST frees the ID.
            if (!existing && error instanceof FolderLimit) {
                await transaction('readwrite', store => store.delete(folder.id));
            }
            throw error;
        }
        const run = {folder, lease: result.lease, count: 0, entries: 0, files: new Map(), bytes: 0,
            skipped: 0, reused: 0, lastProgress: now, expires: now + 90000};
        // A late response still owns a lease. Release it without opening or indexing files.
        try {
            checkStart(ticket);
            await transaction('readwrite', store => store.put(folder));
            checkStart(ticket);
        } catch (error) {
            await api('pause', folder, run).catch(() => {});
            throw error;
        }
        return run;
    }
    async function scan(handle, previous, grantRef = previous?.grant_ref || null) {
        if (invalid || !attached || scanning) return;
        const ticket = preparation;
        scanning = true;
        busy(true);
        clearSearch();
        el('search').hidden = true;
        notify('Проверяем доступ…');
        let run, message;
        try {
            checkStart(ticket);
            // Permission prompts must start in the click gesture, before lock or network waits.
            let granted = 'granted';
            if (grantRef) await allowed({handle, grant_ref: grantRef});
            else granted = await device.request(handle).catch(error => {
                if (error.name === 'NotAllowedError') return 'denied';
                throw error;
            });
            checkStart(ticket);
            run = await withRegistry(() => reserve(handle, previous, ticket, grantRef));
            checkStart(ticket);
            const {folder} = run;
            window.dispatchEvent(new Event('app:browser-folder-changed'));
            const interrupted = new Promise((_, reject) => { run.interrupt = reject; });
            active = run;
            if (granted !== 'granted') throw new Notice(denied);
            el('folder').hidden = false;
            el('folder-name').textContent = folder.handle.name || 'Локальная папка';
            el('scope').textContent = task ? 'Задача №' + task : 'Личная папка';
            el('progress').textContent = 'Проверяем папку…';
            for (const id of ['scan', 'remove']) el(id).hidden = true;
            el('pause').hidden = false;
            notify('');
            run.timer = setInterval(() => { run.beat = heartbeat(run); }, 20000);
            const work = async () => {
                check(run);
                await index(run);
                await run.beat;
                check(run);
            };
            await Promise.race([work(), interrupted]);
            clearInterval(run.timer);
            run.finishing = true;
            const response = await api('complete', folder, run);
            if (response.state !== 'complete') throw new Notice(unavailable);
            message = 'Индекс готов. Без изменений: ' + run.reused + ' · Пропущено по размеру или кодировке: ' + run.skipped;
        } catch (error) {
            message = problem(error);
            if (run) {
                run.stopped = true;
                clearInterval(run.timer);
                el('progress').textContent = 'Приостанавливаем проверку…';
                try { await api('pause', run.folder, run); } catch { /* Server expires the lease independently. */ }
            }
        } finally {
            active = null;
            el('pause').hidden = true;
            el('remove').hidden = false;
            window.dispatchEvent(new Event('app:browser-folder-changed'));
            if (attached && !invalid) {
                await refresh(run?.folder.id || previous?.id);
                notify(message);
            }
            scanning = false;
            onIdle();
        }
    }
    el('choose').onclick = async () => {
        try {
            const epoch = version;
            const handle = await device.pick();
            if (epoch === version) await scan(handle);
        } catch (error) {
            if (error.name !== 'AbortError') notify(problem(error));
        }
    };
    el('scan').onclick = () => scan(selected.handle, selected);
    el('pause').onclick = () => stop(paused);
    el('reload').onclick = () => refresh(selected?.id);
    el('granted').hidden = !window.FolderSelection;
    el('granted').onclick = async () => {
        const epoch = version;
        const verify = async () => {
            const data = await api('selection-context');
            return attached && !invalid && epoch === version &&
                data.user_id === viewer.user_id && data.tenant_id === viewer.tenant_id;
        };
        try {
            const grants = device.forScope(page.userId, page.tenantId, verify);
            const allowedRefs = (await grants.list()).filter(row => row.status === 'ready').map(row => row.ref);
            if (!allowedRefs.length) throw new Notice('Нет доступных папок. Проверьте разрешения в «Моих подключениях».');
            const refs = await window.FolderSelection.open({launcher: el('granted'), provider: 'device', allowedRefs});
            if (!refs || epoch !== version) return;
            if (refs.length !== 1) throw new Notice('Для проверки выберите одну папку.');
            const handle = await grants.readHandle(refs[0]);
            if (epoch === version) await scan(handle, undefined, refs[0]);
        } catch (error) {
            if (epoch === version) notify(problem(error));
        }
    };

    el('remove').onclick = async () => {
        const folder = selected;
        if (!await window.uiConfirm({
            title: 'Убрать папку?',
            message: folder.state === 'orphan' ? 'Локальный индекс будет удалён. Исходные файлы сохранятся.' :
                'Будут удалены запись проверки и индекс в этом браузере. Исходные файлы сохранятся. ' +
                'На другом устройстве очистите данные сайта отдельно.',
            label: 'Убрать'
        })) return;
        busy(true);
        clearSearch();
        try {
            await withRegistry(async () => {
                const rows = await status();
                const row = rows.find(item => item.folder_id === folder.id);
                const root = await transaction('readonly', roots => roots.get(folder.id));
                if (folder.state === 'orphan') {
                    // Empty status cannot rule out a late first POST. Keep the only retry identity.
                    if (invalid || row || !root || root.pending || root.generation !== folder.generation) {
                        throw new Notice(changed);
                    }
                } else {
                    if (root?.generation !== folder.generation || row?.task_id !== folder.task_id) {
                        throw new Notice(changed);
                    }
                    await api('remove', folder);
                }
                await transaction('readwrite', (roots, files) => {
                    roots.delete(folder.id);
                    files.delete(range(folder.id));
                });
            });
            window.dispatchEvent(new Event('app:browser-folder-changed'));
            await refresh();
            notify('Папка удалена из списка. Для отзыва разрешения откройте настройки сайта в браузере.');
        } catch (error) {
            await refresh(folder.id);
            notify(problem(error));
        }
    };

    async function verifySearch(folder, epoch) {
        const rows = await status();
        const root = await transaction('readonly', roots => roots.get(folder.id));
        if (root?.generation !== folder.generation ||
            !rows.some(row => row.folder_id === folder.id && row.state === 'complete' && row.task_id === folder.task_id)) {
            throw new Notice('Индекс изменился или недоступен. Проверьте статус.');
        }
        if ((root.grant_ref || null) !== (folder.grant_ref || null)) throw new Notice(grantDenied);
        await allowed(root);
        if (epoch !== version) throw new Notice('');
    }
    function addMatch(folder, path, text, epoch) {
        const article = document.createElement('article');
        const heading = document.createElement('h3');
        heading.textContent = path;
        heading.dir = 'auto';
        const excerpt = document.createElement('p');
        excerpt.textContent = text;
        const actions = document.createElement('div');
        actions.className = 'ui-toolbar';
        function action(label, transfer) {
            const button = document.createElement('button');
            button.className = 'ui-button';
            button.type = 'button';
            button.textContent = label;
            button.onclick = async () => {
                button.disabled = true;
                try {
                    await verifySearch(folder, epoch);
                    await transfer();
                } catch (error) {
                    if (epoch !== version) return;
                    clearSearch();
                    notify(problem(error));
                } finally {
                    button.disabled = false;
                }
            };
            actions.append(button);
        }
        if (insert) {
            action('Вставить фрагмент в черновик', () => {
                if (!insert?.({text, ...viewer, task_id: task})) throw new Notice('Откройте поиск из этого чата ещё раз.');
                el('matches').textContent = 'Фрагмент вставлен в черновик. Проверьте текст перед отправкой.';
            });
        }
        action('Скопировать фрагмент', async () => {
            try {
                await navigator.clipboard.writeText(text);
                el('matches').textContent = 'Фрагмент скопирован.';
            } catch { el('matches').textContent = 'Выделите фрагмент и скопируйте вручную.'; }
        });
        article.append(heading, excerpt, actions);
        el('results').append(article);
    }
    el('query').onkeydown = event => {
        if (event.isComposing) return;
        if (event.key === 'Escape') {
            // A populated native search input otherwise consumes Escape just to clear its value.
            event.preventDefault();
            event.stopPropagation();
            body.closest('dialog')?.close();
        } else if (event.key === 'Enter') {
            event.preventDefault();
            el('find').click();
        }
    };
    el('find').onclick = async () => {
        const query = el('query').value.trim().toLowerCase();
        const folder = selected;
        const epoch = ++version;
        el('results').replaceChildren();
        el('matches').textContent = '';
        notify('');
        if (!query || folder?.state !== 'complete') return;
        try {
            if (!folder.grant_ref && await device.request(folder.handle) !== 'granted') throw new Notice(denied);
            await verifySearch(folder, epoch);
            const matches = [];
            await transaction('readonly', (_, files) => {
                const cursor = files.openCursor(range(folder.id));
                cursor.onsuccess = () => {
                    const item = cursor.result;
                    if (!item || epoch !== version) return;
                    const text = item.value.text;
                    const at = text?.toLowerCase().indexOf(query) ?? -1;
                    if (at >= 0) {
                        const offset = Math.max(0, at - 160);
                        matches.push([item.key[1], text.slice(offset, offset + 480)]);
                    }
                    if (matches.length < 20) item.continue();
                };
            });
            if (epoch !== version) return;
            await verifySearch(folder, epoch);
            for (const [path, text] of matches) addMatch(folder, path, text, epoch);
            el('matches').textContent = matches.length ?
                'Показано файлов: ' + matches.length + '. До 20 файлов и 480 символов на файл.' :
                'Совпадений нет. Для проверки новых файлов обновите индекс.';
        } catch (error) {
            if (epoch === version) notify(problem(error));
        }
    };

    return {
        async show(id, onInsert) {
            attached = true;
            insert = onInsert;
            if (scanning) return;
            if (!device?.supported() || !window.AbortSignal?.timeout) {
                notify('Выбор папок недоступен. Откройте сайт по HTTPS в актуальном Chrome или Edge на компьютере.');
                return;
            }
            try {
                db = await connect();
                if (!attached || invalid) return db.close();
                unsubscribe ||= scopedGrants().subscribe(grantChanged);
                await refresh(id);
            } catch (error) {
                notify(problem(error));
            }
        },
        hide() {
            attached = false;
            insert = null;
            clearSearch();
            onIdle();
        },
        dispose() {
            if (attached || scanning) return false;
            db?.close();
            unsubscribe?.();
            unsubscribe = null;
            return true;
        },
        interrupt(revoke = false) {
            preparation++;
            clearSearch();
            if (revoke) invalid = true;
            stop(revoke ? paused : unavailable);
        },
    };
};
