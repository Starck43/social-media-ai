/* Local folder handles and labels stay in this browser. Settings grants are not scan records. */
(() => {
    'use strict';

    const permission = {mode: 'read'};
    const failure = (name = 'NotAllowedError') => new DOMException('Device folder unavailable', name);
    const supported = () => Boolean(window.isSecureContext && window.showDirectoryPicker &&
        window.indexedDB && window.crypto?.randomUUID && navigator.locks);
    const pick = () => window.showDirectoryPicker({...permission});
    const query = handle => handle.queryPermission({...permission});
    const request = handle => handle.requestPermission({...permission});
    const same = (left, right) => left.isSameEntry(right);

    function open(name, upgrade) {
        return new Promise((resolve, reject) => {
            const pending = indexedDB.open(name, 1);
            pending.onupgradeneeded = () => upgrade(pending.result);
            pending.onsuccess = () => {
                const db = pending.result;
                db.onversionchange = () => db.close();
                resolve(db);
            };
            pending.onerror = () => reject(pending.error);
        });
    }

    function scopeId(value) {
        const id = String(value);
        if (!/^[1-9]\d*$/.test(id)) throw failure();
        return id;
    }

    function forScope(userId, tenantId, verify = () => true) {
        const name = 'folder-device-grants:' + scopeId(userId) + ':' + scopeId(tenantId);
        let cache = new Map();
        let refresh = 0;
        async function checkCurrent() {
            if (await verify() !== true) throw failure();
        }

        // A single record lets IndexedDB atomically replace the generation and all affected refs.
        // Async browser calls run outside the IDB transaction but inside the origin-wide write lock.
        const read = db => transaction(db, 'readonly', store => store.get('scope'));
        const commit = (db, before, rows) => transaction(db, 'readwrite', (store, tx) => {
            const current = store.get('scope');
            current.onsuccess = () => {
                if ((current.result?.revision ?? null) !== (before?.revision ?? null)) {
                    tx.abort();
                    return;
                }
                store.put({revision: crypto.randomUUID(), rows}, 'scope');
            };
        });
        async function use(callback, write = false) {
            if (!supported()) throw failure('NotSupportedError');
            const db = await open(name, db => db.createObjectStore('grants'));
            try {
                const run = () => callback(db);
                return await (write ? navigator.locks.request(name, run) : run());
            } finally {
                db.close();
            }
        }
        const view = (row, status) => ({ref: row.ref, label: row.handle.name || 'Локальная папка', status});
        async function status(row) {
            if (row.revoked) return 'revoked';
            try {
                return await query(row.handle) === 'granted' ? 'ready' : 'permission-required';
            } catch (error) {
                if (error.name === 'NotAllowedError' || error.name === 'SecurityError') return 'permission-required';
                return 'stale';
            }
        }

        async function list() {
            const turn = ++refresh;
            return use(async db => {
                for (let retry = 0; retry < 3; retry++) {
                    const before = await read(db);
                    const rows = before?.rows ?? [];
                    const result = await Promise.all(rows.map(async row => view(row, await status(row))));
                    await checkCurrent();
                    if ((await read(db))?.revision === before?.revision) {
                        if (turn === refresh) cache = new Map(rows.map(row => [row.ref, row]));
                        return result;
                    }
                }
                throw failure('InvalidStateError');
            });
        }

        async function choose() {
            if (!supported()) throw failure('NotSupportedError');
            // Invoke the system picker before awaiting anything. Record concurrent policy edits while it is open.
            const selected = pick();
            const [handle, observed] = await Promise.all([selected, use(read)]);
            if (handle.kind !== 'directory' || await query(handle) !== 'granted') throw failure();

            return use(async db => {
                const before = await read(db);
                if (before?.revision !== observed?.revision) throw failure('InvalidStateError');
                const rows = before?.rows ?? [];
                for (const row of rows) {
                    if (await same(row.handle, handle)) {
                        // A revoked folder must be restored explicitly, not silently replaced.
                        if (row.revoked) throw failure();
                        if (await query(row.handle) !== 'granted') throw failure();
                        await checkCurrent();
                        cache.set(row.ref, row);
                        return view(row, 'ready');
                    }
                }
                if (rows.length >= 32) throw failure('QuotaExceededError');
                const row = {ref: crypto.randomUUID(), handle, revoked: false};
                if (await query(handle) !== 'granted') throw failure();
                await checkCurrent();
                await commit(db, before, [...rows, row]);
                cache.set(row.ref, row);
                return view(row, 'ready');
            }, true);
        }

        async function change(ref, restore) {
            const cached = cache.get(ref);
            // Start the native prompt during the click; without a current list entry, fail closed.
            if (restore && (!cached || await request(cached.handle) !== 'granted')) throw failure();

            return use(async db => {
                const before = await read(db);
                const row = before?.rows.find(row => row.ref === ref);
                if (!row || (!restore && row.revoked)) throw failure('NotFoundError');
                if (restore && await query(row.handle) !== 'granted') throw failure();
                await checkCurrent();
                const replacement = {...row, ref: crypto.randomUUID(), revoked: !restore};
                await commit(db, before, before.rows.map(row => row.ref === ref ? replacement : row));
                cache.delete(ref);
                cache.set(replacement.ref, replacement);
                return view(replacement, restore ? 'ready' : 'revoked');
            }, true);
        }

        async function forget(ref) {
            await use(async db => {
                const before = await read(db);
                const row = before?.rows.find(row => row.ref === ref && row.revoked);
                if (!row) throw failure('NotFoundError');
                await checkCurrent();
                await commit(db, before, before.rows.filter(row => row.ref !== ref));
                cache.delete(ref);
            }, true);
        }

        async function resolveGranted(refs) {
            if (!Array.isArray(refs) || !refs.length || refs.length > 32 ||
                refs.some(ref => typeof ref !== 'string') || new Set(refs).size !== refs.length) throw failure();
            const requested = [...refs];
            const resolve = (snapshot, ref) => snapshot?.rows.find(row => row.ref === ref && !row.revoked);
            return use(async db => {
                const before = await read(db);
                const rows = requested.map(ref => resolve(before, ref));
                if (rows.some(row => !row)) throw failure('NotFoundError');
                const states = await Promise.all(rows.map(status));
                if (states.some(state => state !== 'ready')) throw failure();
                await checkCurrent();
                const after = await read(db);
                // A sibling edit may advance the global revision without invalidating these refs.
                if (requested.some(ref => !resolve(after, ref))) throw failure('NotFoundError');
                return rows;
            });
        }

        const validateMany = async refs => (await resolveGranted(refs)).map(row => view(row, 'ready'));
        // The shared picker still returns opaque refs. Only an explicit manual scan resolves a handle.
        const readHandle = async ref => (await resolveGranted([ref]))[0].handle;
        return Object.freeze({supported, list, choose, forget, validateMany, readHandle,
            validate: async ref => (await validateMany([ref]))[0],
            restore: ref => change(ref, true), revoke: ref => change(ref, false)});
    }

    function transaction(db, mode, callback) {
        return new Promise((resolve, reject) => {
            const tx = db.transaction('grants', mode);
            tx.onabort = () => reject(tx.error || failure('InvalidStateError'));
            const result = callback(tx.objectStore('grants'), tx);
            tx.oncomplete = () => resolve(result?.result);
        });
    }

    window.FolderDeviceGrants = Object.freeze({forScope, supported, pick, query, request, same, open});
})();
