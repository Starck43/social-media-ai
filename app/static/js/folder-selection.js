/* Settings owns the grant. This dialog returns identities, never read authority. */
(() => {
    'use strict';
    const confirmations = {
        revoke: {
            title: 'Отозвать доступ к папке?',
            message: 'Приложение потеряет доступ к этой папке в текущем пространстве. После восстановления доступа её нужно снова выбрать в задачах.',
            label: 'Отозвать доступ',
        },
        forget: {
            title: 'Забыть папку?',
            message: 'Папка исчезнет из списка в этом браузере. Файлы на устройстве сохранятся.',
            label: 'Забыть папку',
        },
        cloudRevoke: {
            title: 'Отозвать доступ к папке?',
            message: 'В этом пространстве приложение потеряет доступ к выбранной папке и её вложенным папкам.',
            label: 'Отозвать доступ',
        },
    };
    const confirmChange = action => window.uiConfirm?.(confirmations[action]) ?? Promise.resolve(false);
    initDeviceSettings();
    const dialog = document.getElementById('folder-selection-dialog');
    if (!dialog) return;
    const part = key => dialog.querySelector('[data-fs-' + key + ']');
    const shelf = dialog.closest('[data-connectors]');
    let session = null;
    const matchesScope = (s, data) => data && String(data.user_id) === s.user && String(data.tenant_id) === s.tenant;
    const live = s => session === s && dialog.open && dialog.isConnected && shelf?.isConnected && s.launcher.isConnected && !s.abort.signal.aborted &&
        shelf.dataset.connectorUser === s.user && shelf.dataset.connectorWorkspace === s.tenant;
    const allowed = (s, ref) => !s.allowed || s.allowed.has(ref);
    const notify = message => { part('notice').textContent = message; };
    const requireLive = s => { if (!live(s)) throw new Error('scope'); };
    function close(value = null) {
        const s = session;
        if (!s) return;
        session = null;
        s.abort.abort();
        if (dialog.open) dialog.close();
        if (s.launcher?.isConnected) (s.launcher.closest('[data-connector-menu]')?.querySelector('[data-popover-trigger]') || s.launcher).focus({preventScroll:true});
        s.resolve(value);
    }
    async function json(s, url, body) {
        requireLive(s);
        const response = await fetch(url, {method: body ? 'POST' : 'GET', redirect:'error',
            body, credentials:'same-origin', cache:'no-store', signal:s.abort.signal,
            headers: {Accept:'application/json'}});
        if (!response.ok) throw new Error('unavailable');
        const data = await response.json();
        requireLive(s);
        return data;
    }
    const post = async (s, action, {choice='', choices=[], offset=0}={}) => {
        requireLive(s);
        if (s.caller) {
            const data = await s.caller.act({action, choice, choices, offset, access:s.access, signal:s.abort.signal});
            requireLive(s); return data;
        }
        return json(s, s.url, new URLSearchParams({
        _csrf:s.view.csrf, scope:s.view.scope, action, choice, choices:JSON.stringify(choices),
        offset:String(offset), access:s.access
        }));
    };
    function checkView(s, data) {
        if (!matchesScope(s, data) || !data.csrf || !data.scope) throw new Error('scope');
        s.view = data;
    }
    // A late list/confirmation must never update a reopened picker or its caller's draft.
    async function run(s, action) {
        if (!live(s) || s.busy) return;
        s.busy = true;
        part('apply').disabled = true;
        try { await action(); }
        catch (e) {
            if (session === s && !live(s)) close();
            else if (session === s && e.name !== 'AbortError') {
                s.failed = true;
                notify('Не удалось подтвердить доступ. Закройте окно и выберите папки заново.');
            }
        } finally {
            if (session === s) {
                s.busy = false;
                updateCount(s);
            }
        }
    }
    function updateCount(s) {
        part('count').textContent = 'Выбрано: ' + s.selected.size;
        part('apply').disabled = !s.selected.size || s.busy || s.failed;
    }
    function actionButton(parent, text, cb) {
        const b = document.createElement('button');
        b.type = 'button'; b.className = 'ui-button ui-button-quiet'; b.textContent = text;
        b.addEventListener('click', cb);
        parent.append(b);
    }
    function row(s, item, isCurrent = false) {
        const li = part('row').content.firstElementChild.cloneNode(true);
        li.dataset.fsRef = item.ref;
        const input = li.querySelector('[data-fs-check]'), status = li.querySelector('[data-fs-status]');
        const buttons = li.querySelector('.folder-selection-row-actions');
        const ok = s.device ? item.status === 'ready' : (s.access === 'list' ? item.list_allowed === true : item.read_allowed === true);
        li.querySelector('[data-fs-label]').textContent = item.label;
        input.checked = s.selected.has(item.ref);
        input.disabled = s.failed || !ok || !allowed(s,item.ref);
        status.textContent = s.device ? ({ready:'',revoked:'Не разрешена в «Моих подключениях»',stale:'Папка недоступна',
            'permission-required':'Требуется разрешение'}[item.status] || '') : (item.read_allowed ? '' : item.list_allowed ? 'Только список' : 'Только навигация');
        input.onchange = () => {
            if (!live(s) || s.busy || s.failed || input.disabled || !ok || !allowed(s,item.ref)) {input.checked=s.selected.has(item.ref); return;}
            if (input.checked && !s.selected.has(item.ref) && s.selected.size >= 8) {
                input.checked = false; notify('За один раз можно выбрать до 8 папок.'); return;
            }
            if (input.checked) s.selected.set(item.ref, item); else s.selected.delete(item.ref);
            updateCount(s);
        };
        if (!s.device && !isCurrent && item.navigation_allowed === true)
            actionButton(buttons,'Открыть',()=>run(s,()=>browse(s,item.choice)));
        if (part('manage').checked && s.manage && !s.failed) {
            if (s.device) {
                if (item.status !== 'revoked')
                    actionButton(buttons,'Убрать из разрешённых',()=>run(s,async()=>{
                        if (!await confirmChange('revoke') || !live(s)) return;
                        await s.device.revoke(item.ref);
                        s.selected.delete(item.ref); await refreshDevice(s);
                    }));
                if (item.status === 'revoked')
                    actionButton(buttons,'Забыть папку',()=>run(s,async()=>{
                        if (!await confirmChange('forget') || !live(s)) return;
                        await s.device.forget(item.ref); s.selected.delete(item.ref); await refreshDevice(s);
                        notify('Папка забыта в «Моих подключениях». Её можно выбрать заново.');
                    }));
                if (item.status === 'revoked' || item.status === 'permission-required')
                    actionButton(buttons,'Разрешить чтение',()=>run(s,async()=>{await s.device.restore(item.ref); await refreshDevice(s);}));
            } else if (item.list_allowed) actionButton(buttons,'Отозвать',()=>run(s,async()=>{
                if (!await confirmChange('cloudRevoke') || !live(s)) return;
                await changeCloud(s,item.choice,false);
            }));
        }
        return li;
    }
    function render(s, focusMode='keep', start=0) {
        requireLive(s);
        const list=part('list'), manage=part('manage').checked && s.manage;
        const before=document.activeElement;
        const restoreFocus=list.contains(before) || part('restrictions').contains(before) ||
            before === part('up') || before === part('more');
        const previous=before?.closest('[data-fs-ref]')?.dataset.fsRef, oldAction=before?.textContent;
        part('device-note').hidden = !s.device || !manage;
        list.replaceChildren();
        if (!s.device && s.page?.current) list.append(row(s,s.page.current,true));
        for (const item of s.rows) list.append(row(s,item));
        part('nav').hidden = !s.page?.current;
        if (s.page?.current) {
            part('current').textContent = s.page.current.label;
            part('up').hidden = !s.page.parent;
        }
        part('more').hidden = !s.page || !Number.isInteger(s.page.next_offset);
        const restrictions = manage && s.view ? s.view.restrictions : [];
        part('limits').hidden = !restrictions?.length;
        part('restrictions').replaceChildren();
        for (const item of restrictions || []) {
            const li=document.createElement('li'), name=document.createElement('span');
            name.textContent=item.label;
            li.append(name);
            actionButton(li,'Снять ограничение',()=>run(s,()=>changeCloud(s,item.choice,true)));
            part('restrictions').append(li);
        }
        updateCount(s);
        if (restoreFocus) {
            const equivalent = [...list.children].find(el => el.dataset.fsRef === previous);
            let target;
            if (focusMode === 'browse') target=part('current');
            else if (focusMode === 'more') {
                const firstNew=list.children[start+(s.page?.current ? 1 : 0)];
                target=firstNew?.querySelector('input:not(:disabled),button') || part('current');
            } else if (equivalent) {
                target=[...equivalent.querySelectorAll('button')].find(b=>b.textContent === oldAction) ||
                    equivalent.querySelector('input:not(:disabled),button');
            }
            (target || (manage ? part('manage') : part('cancel'))).focus({preventScroll:true});
        }
    }
    async function refreshDevice(s) {
        const rows=await s.device.list(); requireLive(s); s.rows=rows; render(s);
        notify(rows.length ? '' : 'Вы пока не добавили ни одной папки.');
    }
    async function browse(s, choice='', offset=0, mode='browse') {
        const start=s.rows.length;
        const page=await post(s,'list',{choice,offset});
        if (page.revision !== s.view.revision) throw new Error('stale');
        s.rows = offset ? [...s.rows,...page.items] : page.items;
        s.page=page; s.pathChoice=choice;
        render(s,offset ? 'more':mode,start); notify('');
    }
    async function refreshCloud(s, mode='keep') {
        if (s.view.root_list_allowed) return browse(s,'',0,mode);
        s.rows=[]; s.page=null; part('manage').checked=s.manage;
        render(s); notify('Доступ к корневой папке ограничен.');
    }
    async function changeCloud(s, choice, restore) {
        if (!s.manage || s.failed) return;
        checkView(s,await post(s,restore ? 'restore':'revoke',{choice}));
        // A new policy epoch invalidates all previous tickets, even when a sibling remains readable.
        s.selected.clear(); await refreshCloud(s);
        notify(restore ? 'Ограничение снято. Остальные ограничения сохраняются.' : 'Доступ к этой папке отозван.');
    }
    async function confirmSelection(s) {
        const refs=[...s.selected.keys()];
        if (!refs.length || !refs.every(ref=>allowed(s,ref))) return;
        const result=s.device ? (await s.device.validateMany(refs)).map(x=>x.ref) :
            (await post(s,'return',{choices:[...s.selected.values()].map(x=>x.choice)})).refs;
        requireLive(s);
        if (!Array.isArray(result) || refs.length !== result.length || !refs.every((id,i)=>result[i] === id))
            throw new Error('changed');
        close([...result]);
    }
    function open({launcher,provider,connectionId,access='read',allowedRefs,cloudCaller}={}) {
        if (session || !shelf || !launcher?.isConnected || !['read','list'].includes(access) ||
            !['device','yandex_disk'].includes(provider) || (allowedRefs != null && !Array.isArray(allowedRefs)) ||
            (provider === 'yandex_disk' && !/^[1-9]\d{0,9}$/.test(String(connectionId)))) return Promise.resolve(null);
        const user=shelf.dataset.connectorUser,tenant=shelf.dataset.connectorWorkspace;
        // Isolated hosts must supply a trusted API which checks the host's narrower grant at issuance AND return.
        // A client allowlist is display-only, not a credential for the unrestricted Settings endpoint.
        if (provider === 'yandex_disk' && (allowedRefs != null || cloudCaller != null) &&
            !(typeof cloudCaller?.open === 'function' && typeof cloudCaller?.act === 'function')) return Promise.resolve(null);
        if (!/^\d+$/.test(user||'') || !/^\d+$/.test(tenant||'')) return Promise.resolve(null);
        return new Promise(resolve=>{
            const s=session={launcher,user,tenant,resolve,access,abort:new AbortController(),selected:new Map(),rows:[],
                allowed:allowedRefs ? new Set(allowedRefs):null,manage:allowedRefs == null && cloudCaller == null,caller:cloudCaller,failed:false};
            const isDevice=provider==='device';
            dialog.showModal();
            part('subtitle').textContent=isDevice ? 'На этом устройстве · только чтение' : 'Яндекс Диск · проверенная папка';
            part('manage').checked=false;
            part('manage').closest('label').hidden=!s.manage;
            part('device-note').hidden=true; part('add').hidden=true; part('more').hidden=true; part('nav').hidden=true; part('limits').hidden=true;
            part('list').replaceChildren(); part('restrictions').replaceChildren();
            notify('Загрузка папок…'); updateCount(s);
            run(s,async()=>{
                if (isDevice) {
                    const verify=async()=>live(s) && matchesScope(s,await json(s,'/web/browser-folders/selection-context'));
                    if (!await verify()) throw new Error('scope');
                    s.device=window.FolderDeviceGrants.forScope(user,tenant,verify);
                    if (!s.device.supported()) {
                        notify('Этот браузер не поддерживает доступ к локальным папкам. Используйте браузер с выбором каталогов.'); return;
                    }
                    part('add').hidden=!s.manage;
                    await refreshDevice(s);
                } else {
                    s.url='/web/knowledge/folders/'+connectionId+'/selections';
                    const view=s.caller ? await s.caller.open({signal:s.abort.signal}) : await json(s,s.url);
                    requireLive(s); checkView(s,view); await refreshCloud(s);
                }
            });
        });
    }
    part('manage').onchange=()=>{if(session && !session.busy && !session.failed) render(session);};
    part('add').onclick=()=>{const s=session;if(s?.device && s.manage && !s.failed) run(s,async()=>{
        try {await s.device.choose();} catch(e) {
            if(e.name==='AbortError') return;
            if(e.name==='QuotaExceededError') {
                part('manage').checked=true; render(s);
                notify('Сохранено 32 папки. Чтобы освободить место, уберите одну из разрешённых, затем нажмите «Забыть папку».');
                part('manage').focus({preventScroll:true});
                return;
            }
            throw e;
        }
        await refreshDevice(s);
    });};
    part('up').onclick=()=>{const s=session;if(s?.page?.parent && !s.failed) run(s,()=>browse(s,s.page.parent.choice));};
    part('more').onclick=()=>{const s=session;if(Number.isInteger(s?.page?.next_offset) && !s.failed) run(s,()=>browse(s,s.pathChoice,s.page.next_offset));};
    part('apply').onclick=()=>{const s=session;if(s && !s.failed) run(s,()=>confirmSelection(s));};
    part('cancel').onclick=()=>close();
    dialog.addEventListener('cancel',e=>{e.preventDefault();close();});
    dialog.addEventListener('close',()=>{if (!dialog.open && session) close();});
    window.addEventListener('app:context-changed',()=>close());
    window.addEventListener('pagehide',()=>close());
    document.addEventListener('click',async event=>{
        const launcher=event.target.closest('[data-folder-open]');
        if (!launcher) return;
        const refs=await open({launcher,provider:launcher.dataset.folderOpen,connectionId:launcher.dataset.folderConnection});
        if (refs && launcher.isConnected) {
            let receipt=launcher.nextElementSibling;
            if (!receipt?.hasAttribute('data-folder-receipt')) {
                receipt=document.createElement('p'); receipt.dataset.folderReceipt=''; receipt.className='ui-muted'; receipt.setAttribute('role','status'); launcher.after(receipt);
            }
            receipt.textContent='Выбрано папок: '+refs.length;
        }
    });
    window.FolderSelection=Object.freeze({open});

    // Settings manages browser grants in place, independently of folder selection for tasks.
    function initDeviceSettings() {
        const dialog = document.getElementById('source-connect-dialog');
        if (!dialog) return;
        const states = {
            ready: 'Только чтение',
            revoked: 'Доступ отозван',
            stale: 'Папка недоступна',
            'permission-required': 'Требуется разрешение',
        };
        let active;
        const stop = () => {
            active?.abort();
            active = null;
        };
        const disconnect = () => {
            if (active && dialog.open) dialog.close();
            stop();
        };
        dialog.addEventListener('app:shell-dialog-open', stop);
        dialog.addEventListener('close', () => { if (!dialog.open) stop(); });
        window.addEventListener('app:context-changed', disconnect);
        window.addEventListener('pagehide', disconnect);
        dialog.addEventListener('shell:popover-mount', event => {
            const panel = event.target.querySelector('[data-device-folders]');
            if (dialog.open && panel && dialog.classList.contains('source-connect-dialog--settings')) mount(panel);
        });

        async function mount(panel) {
            stop();
            const abort = active = new AbortController();
            const {connectorUser: user, connectorWorkspace: tenant} = dialog.dataset;
            const live = () => active === abort && dialog.open && dialog.contains(panel) &&
                dialog.dataset.connectorUser === user && dialog.dataset.connectorWorkspace === tenant;
            const status = panel.querySelector('[data-device-status]');
            const list = panel.querySelector('[data-device-list]');
            const empty = panel.querySelector('[data-device-empty]');
            const savedList = panel.querySelector('[data-device-saved]');
            const count = panel.querySelector('[data-device-count]');
            const add = [...panel.querySelectorAll('[data-device-add]')];
            const template = panel.querySelector('[data-device-row]');
            const grants = window.FolderDeviceGrants;
            let busy = false;

            async function verify() {
                if (!live()) return false;
                const response = await fetch('/web/browser-folders/selection-context', {
                    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal: abort.signal,
                    headers: {Accept: 'application/json'},
                });
                if (!response.ok) return false;
                const scope = await response.json();
                return live() && String(scope.user_id) === user && String(scope.tenant_id) === tenant;
            }

            async function refresh(device) {
                const folders = await device.list();
                if (!live()) return;
                list.replaceChildren(...folders.map(folder => {
                    const row = template.content.firstElementChild.cloneNode(true);
                    row.querySelector('bdi').textContent = folder.label;
                    row.querySelector('.drive-node-name').title = folder.label;
                    const menu = row.querySelector('[data-connector-menu]');
                    const label = 'Действия: ' + folder.label;
                    menu.querySelector('[data-popover-trigger]').setAttribute('aria-label', label);
                    menu.querySelector('[data-popover-trigger]').title = label;
                    menu.querySelector('.connector-menu-panel').setAttribute('aria-label', label);
                    menu.querySelector('.connector-menu-name').textContent = folder.label;
                    row.querySelector('.drive-node-meta').textContent = states[folder.status];
                    for (const button of row.querySelectorAll('[data-device-action]')) {
                        const action = button.dataset.deviceAction;
                        const visible = action === 'revoke' ? folder.status !== 'revoked' :
                            action === 'forget' ? folder.status === 'revoked' :
                                ['revoked', 'permission-required'].includes(folder.status);
                        if (!visible) {
                            button.remove();
                            continue;
                        }
                        button.setAttribute('aria-label', button.title + ': ' + folder.label);
                        button.onclick = () => change(device, action, folder.ref, row);
                    }
                    return row;
                }));
                empty.hidden = folders.length !== 0;
                savedList.hidden = folders.length === 0;
                count.textContent = 'Рабочие папки · ' + folders.length;
                // Mount only newly cloned row menus, not the surrounding
                // connector dialog (which would restart permission discovery).
                list.dispatchEvent(new CustomEvent('shell:popover-mount', {bubbles: true}));
                status.textContent = '';
            }

            async function change(device, action, ref, row) {
                if (busy || !live()) return;
                busy = true;
                panel.setAttribute('aria-busy', 'true');
                let saved = false;
                try {
                    if (confirmations[action] && (!await confirmChange(action) || !live())) return;
                    // Keep native picker/permission calls in the original click's user activation.
                    await device[action](ref);
                    saved = true;
                    if (!live()) return;
                    const index = row ? [...list.children].indexOf(row) : -1;
                    const returnFocus = row?.contains(document.activeElement);
                    await refresh(device);
                    if (live() && (returnFocus || !row)) {
                        const target = list.children[index]?.querySelector('button') ||
                            add.find(button => !button.closest('[hidden]'));
                        target?.focus({preventScroll: true});
                    }
                } catch (error) {
                    if (!live() || error.name === 'AbortError') return;
                    if (saved) {
                        list.replaceChildren();
                        savedList.hidden = true;
                        empty.hidden = true;
                        status.textContent = 'Не удалось обновить список папок. Откройте подключение заново.';
                        status.focus({preventScroll: true});
                    } else {
                        status.textContent = error.name === 'QuotaExceededError'
                            ? 'Сохранено 32 папки. Чтобы добавить новую, освободите место через «Забыть папку».'
                            : 'Не удалось обновить доступ к папке. Откройте подключение заново и проверьте разрешения браузера.';
                    }
                } finally {
                    busy = false;
                    panel.removeAttribute('aria-busy');
                }
            }

            try {
                if (!/^[1-9]\d*$/.test(user) || !/^[1-9]\d*$/.test(tenant) || !await verify()) throw new Error('scope');
                if (!grants?.supported()) {
                    status.textContent = 'Этот браузер не поддерживает доступ к локальным папкам.';
                    return;
                }
                const device = grants.forScope(user, tenant, verify);
                await refresh(device);
                if (!live()) return;
                add.forEach(button => button.onclick = () => change(device, 'choose'));
            } catch {
                if (live()) status.textContent = 'Не удалось загрузить локальные папки.';
            }
        }
    }
})();
