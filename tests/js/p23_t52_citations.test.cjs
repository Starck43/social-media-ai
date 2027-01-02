const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeChatFixture() {
    const posts = [];
    const window = { location: { search: '' }, __chatConversation: { value: 'main' } };
    window.parent = window;
    const chat = vm.runInNewContext(fs.readFileSync('app/static/js/chat.js', 'utf8') + '\nchatApp()', {
        URLSearchParams,
        AbortController,
        setInterval,
        clearInterval,
        window,
        document: {
            querySelector: s => (s.includes('_csrf') ? { value: 'csrf-token' } : null),
            addEventListener() {},
        },
        sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        fetch: async (url, opts) => {
            if (opts.method === 'POST') posts.push([url, Object.fromEntries(opts.body)]);
            return {
                ok: true,
                json: async () => ({
                    ok: true,
                    messages: [
                        { id: 10, role: 'user', content: 'Проверь цены' },
                        {
                            id: 11,
                            role: 'assistant',
                            content: 'Цена снизилась [1].',
                            strict_grounded: true,
                            source_refs: [
                                {
                                    index: 1,
                                    source_type: 'telegram',
                                    title: 'Прайс конкурента',
                                    boundary: 'cloud',
                                    excerpt: 'Скидка 12%',
                                    open_url: 'https://t.me/rival/42',
                                },
                            ],
                        },
                    ],
                }),
            };
        },
    });
    chat.$refs = {
        input: { value: '', style: {}, focus() {} },
        messages: { scrollHeight: 100, scrollTop: 0 },
    };
    chat.$nextTick = () => {};
    return { chat, posts };
}

test('injectCitationPins renders valid pins, ignores unknown indices, skips code blocks, and escapes titles', () => {
    const { chat } = makeChatFixture();
    const refs = [
        {
            index: 1,
            title: 'Прайс "<script>alert(1)</script>"',
            open_url: 'https://example.org/p1',
        },
    ];
    const html = '<p>Скидка 12% [1], неизвестный [99], код <code>items[1]</code>.</p>';
    const out = chat.injectCitationPins(html, refs);
    assert.match(out, /class="chat-citation-pin" data-citation-index="1"/);
    assert.match(out, /<code>items\[1\]<\/code>/);
    assert.match(out, /неизвестный \[99\]/);
    assert.doesNotMatch(out, /<script>/);
});

test('safeCitationUrl allows public https and internal /web/ paths while rejecting javascript/data/protocol-relative', () => {
    const { chat } = makeChatFixture();
    assert.equal(chat.safeCitationUrl('https://example.org/doc'), 'https://example.org/doc');
    assert.equal(chat.safeCitationUrl('/web/documents/7'), '/web/documents/7');
    assert.equal(chat.safeCitationUrl('javascript:alert(1)'), '');
    assert.equal(chat.safeCitationUrl('data:text/html,hi'), '');
    assert.equal(chat.safeCitationUrl('//evil.example/x'), '');
    assert.equal(chat.safeCitationUrl('/etc/passwd'), '');
});

test('inspectSourceRef switches to materials tab and askAboutInspectedSource drafts follow-up prompt', () => {
    const { chat } = makeChatFixture();
    let drafted = '';
    chat.draftAction = text => { drafted = text; };
    const ref = { index: 2, title: 'Договор поставки', boundary: 'cloud', excerpt: 'Срок 14 дней' };
    chat.inspectSourceRef(ref, 11);
    assert.equal(chat.workspaceTab, 'materials');
    assert.equal(chat.inspectedSource.index, 2);
    assert.equal(chat.inspectedMessageId, 11);
    chat.askAboutInspectedSource();
    assert.match(drafted, /\[2\]/);
    assert.match(drafted, /Договор поставки/);

    // Revoked sources must not draft an ask-about-fact prompt.
    drafted = '';
    chat.inspectSourceRef({ index: 3, title: 'Источник недоступен', revoked: true }, 11);
    chat.askAboutInspectedSource();
    assert.equal(drafted, '');
});

test('sendMessage sends strict_grounded=1 only when strictGrounded toggle is enabled', async () => {
    const { chat, posts } = makeChatFixture();
    chat.strictGrounded = true;
    await chat.sendMessage('Проверь цены');
    assert.equal(posts.length, 1);
    assert.equal(posts[0][1].strict_grounded, '1');

    chat.strictGrounded = false;
    await chat.sendMessage('Обычный вопрос');
    assert.equal(posts.length, 2);
    assert.equal('strict_grounded' in posts[1][1], false);
});
