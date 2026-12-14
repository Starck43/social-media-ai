const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function fixture(ask, search = '?embedded=1', panel = null) {
    const posts = [];
    const window = { location: { search }, __chatConversation: { value: 'task:83' } };
    window.parent = window;
    const chat = vm.runInNewContext(fs.readFileSync('app/static/js/chat.js', 'utf8') + '\nchatApp()', {
        URLSearchParams, window,
        document: { querySelector: s => s.includes('_csrf') ? { value: 'csrf-token' } : null, addEventListener() {} },
        sessionStorage: { getItem: key => key === 'chat.workspace.panel' ? panel : null },
        uiConfirm: ask,
        fetch: async (url, opts) => {
            if (opts.method === 'POST') posts.push([url, Object.fromEntries(opts.body)]);
            return { ok: true, json: async () => ({ ok: true, messages: [{ id: 2, role: 'user', content: 'Keep' }] }) };
        },
    });
    chat.$refs = {};
    chat.messages = [{ id: 1 }, { id: 2 }];
    chat.$nextTick = () => {};
    return { chat, posts };
}

test('delete needs explicit consent for the same selected message and conversation', async () => {
    for (const result of [false, null, 'yes', true]) {
        const { chat, posts } = fixture(async () => result);
        await chat.requestConfirmation('delete', 1);
        assert.deepEqual(posts, result === true
            ? [['/chat/message/1/delete', { _csrf: 'csrf-token', conversation: 'task:83' }]] : []);
    }
    const { chat, posts } = fixture(async () => true);
    await chat.requestConfirmation('delete', 42);
    const pending = chat.requestConfirmation('delete', 1);
    chat.conversation = { value: 'main' };
    await pending;
    assert.deepEqual(posts, []);
});

test('missing confirmation script explains the refusal and never writes', async () => {
    const { chat, posts } = fixture(undefined);
    await chat.requestConfirmation('delete', 1);
    assert.deepEqual(posts, []);
    assert.match(chat.notice, /подтвержден/);
});

test('embedded scroll-to-bottom moves only the transcript', () => {
    const { chat } = fixture(undefined);
    chat.$refs = { messages: { scrollHeight: 1400 }, form: { scrollIntoView: () => assert.fail('outer scroll') } };
    chat.scrollToBottom();
    assert.equal(chat.$refs.messages.scrollTop, 1400);
});

test('direct embedded URL never overlays messages with the standalone context panel', () => {
    for (const saved of [null, 'open', 'closed']) {
        const embedded = fixture(undefined, '?conversation=task:83&embedded=1', saved).chat;
        embedded.init();
        assert.equal(embedded.panelOpen, false);
        const standalone = fixture(undefined, '?conversation=task:83', saved).chat;
        standalone.init();
        assert.equal(standalone.panelOpen, saved !== 'closed');
    }
});
