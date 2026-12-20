const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

test('task selection and message share only the canonical conversation', async () => {
    const window = {location: {search: ''}, history: {replaceState() {}}};
    window.parent = window;
    const requests = [];
    const context = {
        window, document: {querySelector: () => null}, URLSearchParams, AbortController, console,
        fetch: async (url, options) => {
            requests.push({url, body: options.body});
            return {ok: true, json: async () => ({
                conversation: {kind: 'task', value: 'task:42', task_id: 42}, messages: [],
            })};
        },
    };
    const source = fs.readFileSync('app/static/js/chat.js', 'utf8');
    const app = vm.runInNewContext(source + '\nchatApp()', context);
    Object.assign(app, {
        $refs: {input: {value: '', style: {}}}, $nextTick() {}, startThinking() {}, stopThinking() {},
    });
    await app.selectWorkspaceTask(42);
    await app.selectWorkspaceTask('42');
    app.awaitingConfirmation = true;
    await app.selectWorkspaceTask('task:42');
    assert.equal(requests.length, 0);
    app.awaitingConfirmation = false;
    const switching = app.selectWorkspaceTask('task:42');
    await app.sendMessage('during switch');
    await switching;
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, '/web/chat?conversation=task%3A42');
    assert.equal(app.conversationParam(), 'task:42');
    // A stale property from an earlier client must never select a second target.
    app.workspaceTaskId = 57;
    await app.sendMessage('after switch');
    assert.equal(requests[1].url, '/web/chat');
    assert.equal(requests[1].body.get('conversation'), 'task:42');
    assert.equal(requests[1].body.has('task_id'), false);
});
