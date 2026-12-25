// Real notification controller with synthetic, scoped HTTP and a controllable clock.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let next = 0;
let snapshot;
const timers = new Map();
const sandbox = {
    URLSearchParams,
    document: { documentElement: { dataset: {}, style: { setProperty() {} } }, addEventListener() {} },
    setTimeout: (callback, ms) => { timers.set(++next, { callback, ms }); return next; },
    clearTimeout: id => timers.delete(id),
    fetch: async () => ({ ok: true, json: async () => snapshot })
};
vm.createContext(sandbox);
vm.runInContext(
    fs.readFileSync(process.argv[2] || 'app/static/js/shell.js', 'utf8') + '\nthis.pref = AttentionPreferences;',
    sandbox
);
const { pref, notificationsBell } = sandbox;
const setup = (ms) => {
    const bell = notificationsBell('fixture', 7, 101, ms);
    bell.preferences = pref.upgrade({ ...pref.defaults(), popup: true });
    bell.preferences.categories.results = 'popup';
    bell.preferencesReady = true;
    return bell;
};
const item = (id, toast_status, extra = {}) => ({
    key: 'notification:user:101:' + id, kind: 'notification', scope: 'personal',
    id, read_id: id, user_id: 101, workspace_id: 7, destination: '/notifications/open/' + id,
    action: 'read', title: 'Задача ' + id, message: '', created_at: '2026-12-25T00:00:00Z',
    category: toast_status === 'error' ? 'errors' : 'results', toast_status, ...extra
});
const refresh = async (bell, items, extra = {}) => {
    snapshot = { context: { user_id: 101, workspace_id: 7 }, count: items.length,
        notifications: items, complete: true, has_more: false, task_events_authorized: true, ...extra };
    await bell.load();
};
(async () => {
    const bell = setup(4000);
    const old = item(1, 'success');
    await refresh(bell, [old]);
    assert.equal(bell.taskToasts.length, 0, 'initial history must not reappear');
    const success = item(2, 'success'), warning = item(3, 'warning'), error = item(4, 'error');
    await refresh(bell, [error, warning, success, old]);
    assert.deepEqual(Array.from(bell.taskToasts, n => n.title).sort(), ['Задача 2', 'Задача 3', 'Задача 4']);
    assert.deepEqual(Array.from(bell.taskToasts, n => bell.toastLabel(n.status)).sort(), ['Ошибка', 'Предупреждение', 'Успех']);
    assert.deepEqual(Array.from(timers.values(), n => n.ms), [4000, 4000, 4000]);
    bell.dismissTaskToast(error.key);
    assert.equal(bell.taskToasts.length, 2);
    for (const timer of [...timers.values()]) timer.callback();
    assert.equal(bell.taskToasts.length, 0);
    assert.equal(timers.size, 0);
    await refresh(bell, [error, warning, success, old]);
    assert.equal(bell.taskToasts.length, 0, 'poll/reconnect must not replay seen notices');
    assert.equal(bell.items.length, 4, 'toast expiry is not an inbox acknowledgement');

    const grouped = setup(4000);
    const group = {group_key: 'same task', title: 'Одинаковый сбой', message: 'Одинаковая причина'};
    const first = item(2, 'error', group), second = item(3, 'error', group);
    await refresh(grouped, [old]);
    await refresh(grouped, [first, old]);
    assert.deepEqual(Array.from(grouped.taskToasts, n => n.key), [first.key]);
    await refresh(grouped, [second, first, old]);
    assert.deepEqual(Array.from(grouped.taskToasts, n => n.key), [first.key, second.key]);
    assert.equal(grouped.rows().filter(n => n.group === grouped.group(first)).length, 1);
    grouped.dismissTaskToast(first.key);
    grouped.dismissTaskToast(second.key);
    await refresh(grouped, [second, first, old]);
    assert.equal(grouped.taskToasts.length, 0);

    await refresh(grouped, [item(4, 'cancelled'), second, first, old]);
    assert.equal(grouped.taskToasts.length, 0, 'cancelled run only belongs in the bell');
    assert.equal(grouped.showPopup(), false);
    assert.equal(grouped.items.length, 4);

    const burst = setup(4000);
    await refresh(burst, [old]);
    await refresh(burst, [item(15, 'success'), item(14, 'success'), item(12, 'success'), item(13, 'success')]);
    assert.deepEqual(Array.from(burst.taskToasts, n => n.title), ['Задача 13', 'Задача 14', 'Задача 15']);
    burst.clearTaskToasts();

    const override = setup(6500);
    await refresh(override, [old]);
    await refresh(override, [success, old]);
    assert.equal([...timers.values()][0].ms, 6500);
    await refresh(override, [item(7, 'warning')], { complete: false, unavailable: ['deliveries'] });
    assert.equal(override.taskToasts.length, 0, 'incomplete snapshot is not fresh proof');
    override.preferences.categories.results = 'center';
    await refresh(override, [item(9, 'success')]);
    assert.equal(override.taskToasts.length, 0);
    override.preferences.categories.results = 'popup';
    await refresh(override, [item(10, 'success', { user_id: 100 })]);
    assert.equal(override.taskToasts.length, 0);
    await refresh(override, [item(11, 'success')]);
    assert.equal(override.taskToasts.length, 1);
    await refresh(override, [], {context: {user_id: 101, workspace_id: 8}});
    assert.equal(override.taskToasts.length, 0);
    assert.equal(override.items.length, 0);
    assert.equal(timers.size, 0);
    console.log('PASS: scoped task toasts, status/title, timing, dismissal, replay and reset');
})().catch(error => { console.error(error); process.exitCode = 1; });
