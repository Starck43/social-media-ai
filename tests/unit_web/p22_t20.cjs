const assert = require('node:assert/strict');
const fs = require('node:fs');
global.document = {querySelector: () => null};
global.window = {location:{search:''}};
window.parent = window;
const chat = new Function(fs.readFileSync('app/static/js/chat.js','utf8')+';return chatApp()')();
const msg = id => ({role:'user', content:String(id), id});
const el = {scrollTop:25,scrollHeight:100};
chat.scrollContainer = () => el;
chat.$nextTick = fn => {el.scrollHeight += 50; fn()};
chat.messages = [msg(2)];
chat.older = {anchor:2,token:'a'};
global.fetch = async () => ({ok:true,json:async()=>({messages:[msg(1),msg(2)],older:null})});
(async () => {
    const stale = chat.loadOlder('messages');
    chat.conversationRequest++;
    await stale;
    assert.deepEqual(chat.messages,[msg(2)]);
    await chat.loadOlder('messages');
    assert.deepEqual(chat.messages,[msg(1),msg(2)]);
    assert.equal(el.scrollTop,75);
    chat.savedCursor = {anchor: 42, token: 'first'};
    const pages = [
        {conversation_tabs: [], saved_cursor: {anchor:22, token:'second'}},
        {conversation_tabs: [{value:'task:1'}], saved_cursor:null},
    ];
    global.fetch = async url => ({ok:true, json:async()=>pages.shift()});
    await chat.loadOlder('tasks');
    assert.equal(chat.savedCursor.token,'second');
    await chat.loadOlder('tasks');
    assert.deepEqual(chat.conversationTabs,[{value:'task:1'}]);
    assert.equal(chat.savedCursor,null);
})();

const storage = new Map();
global.localStorage = {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)};
let opens = 0, picks = 0;
function clickClip(key) {
    window.__chatAttachmentKey = key;
    const instance = new Function(fs.readFileSync('app/static/js/chat.js','utf8')+';return chatApp()')();
    instance.attachmentPolicy = {enabled: true};
    instance.$refs = {attachmentInfo: {showModal: () => opens++}, attachmentInput: {click: () => picks++}};
    instance.handleAttachClick();
}
clickClip('chat:attachment-info:1:1');
assert.deepEqual([opens, picks], [1, 0]);
clickClip('chat:attachment-info:1:1');
assert.deepEqual([opens, picks], [1, 1]);
clickClip('chat:attachment-info:1:2');
assert.deepEqual([opens, picks], [2, 1]);
