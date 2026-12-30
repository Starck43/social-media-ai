// No application imports, database, browser packages or live requests required.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const code = fs.readFileSync(path.join(__dirname, '../../app/static/js/ui-confirm.js'), 'utf8');

function setup({ missing = false, broken = false } = {}) {
    class Element {
        constructor(dataset = {}) { this.dataset = dataset; this.listeners = {}; this.isConnected = true; }
        hasAttribute(name) { return name === 'data-confirm' && Object.hasOwn(this.dataset, 'confirm'); }
        addEventListener(name, fn) { this.listeners[name] = fn; }
        fire(name, extra = {}) {
            const event = { target: this, preventDefault() { this.prevented = true; }, stopPropagation() {}, ...extra };
            this.listeners[name]?.(event);
            return event;
        }
        focus() { document.activeElement = this; }
    }
    class Form extends Element {
        requestSubmit(submitter) {
            this.replayed = submitter;
            if (this.invalid && !submitter?.formNoValidate) return;
            const event = submit(this, submitter);
            if (!event.prevented) { this.requests = (this.requests || 0) + 1; this.busy = true; }
        }
    }
    const cancel = new Element(), accept = new Element(), title = new Element(), message = new Element();
    const dialog = new Element(), emailField = new Element(), email = new Element();
    emailField.querySelector = selector => selector === 'input' ? email : null;
    dialog.querySelector = selector => ({
        '[data-confirm-cancel]': cancel,
        '[data-confirm-accept]': accept,
        '[data-confirm-email-field]': emailField,
    })[selector] || null;
    dialog.showModal = () => { if (broken) throw Error('unavailable'); dialog.open = true; };
    dialog.close = () => { dialog.open = false; dialog.fire('close'); };
    dialog.getBoundingClientRect = () => ({ left: 10, right: 100, top: 10, bottom: 100 });
    const document = {
        body: { style: { overflow: 'auto' } }, activeElement: cancel,
        getElementById: id => ({ 'ui-confirm': missing ? null : dialog, 'ui-confirm-title': title, 'ui-confirm-message': message })[id],
        addEventListener(name, fn, capture) { assert.equal(capture, true); this[name] = fn; },
    };
    function submit(form, submitter) {
        const event = { target: form, submitter, preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
        document.submit(event);
        return event;
    }
    const sandbox = { document, HTMLFormElement: Form };
    vm.runInNewContext(code, sandbox);
    const form = new Form({ confirm: 'Delete #42?', confirmTitle: 'Delete?', confirmLabel: 'Delete forever' });
    const button = new Element(); button.form = form;
    return { form, button, dialog, document, title, message, accept, cancel, email, emailField, submit, Form, Element, uiConfirm: sandbox.uiConfirm };
}

test('opening stops submit and busy handlers; acceptance replays original submitter once', () => {
    const h = setup(); const event = h.submit(h.form, h.button);
    assert.equal(event.prevented, true); assert.equal(event.stopped, true);
    assert.equal(h.form.busy, undefined); assert.equal(h.dialog.open, true);
    assert.equal(h.document.activeElement, h.cancel); assert.equal(h.document.body.style.overflow, 'hidden');
    assert.equal(h.title.textContent, 'Delete?'); assert.equal(h.message.textContent, 'Delete #42?');
    assert.equal(h.accept.textContent, 'Delete forever');
    h.accept.fire('click'); h.accept.fire('click');
    assert.equal(h.form.requests, 1); assert.equal(h.form.replayed, h.button);
    assert.equal(h.document.activeElement, h.button); assert.equal(h.document.body.style.overflow, 'auto');
});

for (const route of ['cancel', 'escape', 'backdrop']) test(`${route} dismisses without submission`, () => {
    const h = setup(); h.submit(h.form, h.button);
    if (route === 'cancel') h.cancel.fire('click');
    if (route === 'escape') assert.equal(h.dialog.fire('cancel').prevented, true);
    if (route === 'backdrop') h.dialog.fire('click', { clientX: 0, clientY: 0 });
    assert.equal(h.dialog.open, false); assert.equal(h.form.requests, undefined);
    assert.equal(h.document.activeElement, h.button); assert.equal(h.document.body.style.overflow, 'auto');
});

test('panel whitespace is not a backdrop click', () => {
    const h = setup(); h.submit(h.form, h.button); h.dialog.fire('click', { clientX: 50, clientY: 50 });
    assert.equal(h.dialog.open, true);
});

test('submitter confirmation overrides form; unrelated save remains untouched', () => {
    const h = setup(); h.form.dataset = {}; h.button.dataset = { confirm: '<img onerror="bad()">', confirmLabel: 'Delete' };
    assert.equal(h.submit(h.form, new h.Element()).prevented, undefined);
    assert.equal(h.submit(h.form, h.button).prevented, true);
    assert.equal(h.message.textContent, '<img onerror="bad()">');
    h.button.formNoValidate = true; h.form.invalid = true;
    h.accept.fire('click'); assert.equal(h.form.requests, 1); assert.equal(h.form.replayed, h.button);
});

test('pending action cannot be replaced by another row', () => {
    const h = setup(); h.submit(h.form, h.button);
    const other = new h.Form({ confirm: 'Other row' }); h.submit(other);
    assert.equal(h.message.textContent, 'Delete #42?');
    h.accept.fire('click'); assert.equal(h.form.requests, 1); assert.equal(other.requests, undefined);
});

test('keyboard submit without submitter works; validation failure consumes approval', () => {
    const h = setup(); h.submit(h.form); h.form.invalid = true; h.accept.fire('click');
    assert.equal(h.form.requests, undefined);
    h.form.invalid = false; assert.equal(h.submit(h.form).prevented, true);
    h.accept.fire('click'); assert.equal(h.form.requests, 1); assert.equal(h.form.replayed, undefined);
});

for (const change of ['detached-form', 'detached-button', 'disabled-button', 'rebound-button']) test(`${change} fails closed`, () => {
    const h = setup(); h.submit(h.form, h.button);
    if (change === 'detached-form') h.form.isConnected = false;
    if (change === 'detached-button') h.button.isConnected = false;
    if (change === 'disabled-button') h.button.disabled = true;
    if (change === 'rebound-button') h.button.form = new h.Form();
    h.accept.fire('click'); assert.equal(h.form.requests, undefined);
});

for (const options of [{ missing: true }, { broken: true }]) test(`unavailable dialog fails closed: ${JSON.stringify(options)}`, () => {
    const h = setup(options); assert.equal(h.submit(h.form, h.button).prevented, true);
    assert.equal(h.form.requests, undefined); assert.equal(h.document.body.style.overflow, 'auto');
});

test('template consumers reuse one shell and no native confirms', () => {
    const root = path.join(__dirname, '../../app/web/templates/web');
    const base = fs.readFileSync(path.join(root, 'base.html'), 'utf8');
    assert.equal(base.split('{% include "web/_confirm.html" %}').length, 2);
    assert.match(base, /defer[^\n]+ui-confirm\.js/);
    for (const name of ['analytics_chains', 'analytics_chain_detail']) {
        const text = fs.readFileSync(path.join(root, `${name}.html`), 'utf8');
        assert.doesNotMatch(text, /\bconfirm\s*\(/);
        assert.match(text, /data-confirm/); assert.match(text, /name="_csrf"/);
    }
    // Job controls now live in SQLAdmin: links lead to the separate, CSRF-bound POST confirmation.
    assert.equal(fs.existsSync(path.join(root, 'jobs.html')), false);
    const admin = path.join(__dirname, '../../app/templates/sqladmin');
    const controls = fs.readFileSync(path.join(admin, '_job_controls.html'), 'utf8');
    const action = fs.readFileSync(path.join(admin, 'action_confirm.html'), 'utf8');
    assert.match(controls, /data-job-action/);
    assert.doesNotMatch(controls, /<form/);
    assert.match(action, /method="post"/);
    assert.match(action, /name="csrf_token"/);
    // The source detail body moved to its own partial so the same markup can
    // render inside the settings/wizard dialog.
    const sourcePage = fs.readFileSync(path.join(root, 'source_detail.html'), 'utf8');
    assert.doesNotMatch(sourcePage, /\bconfirm\s*\(/);
    assert.match(sourcePage, /include "web\/_source_detail_body.html"/);
    const source = fs.readFileSync(path.join(root, '_source_detail_body.html'), 'utf8');
    assert.doesNotMatch(source, /\bconfirm\s*\(/);
    assert.match(source, /data-confirm/); assert.match(source, /name="_csrf"/);
    assert.match(source, /analytics_count/);
    // Current deletion readiness is computed upstream, not by a raw usage count.
    assert.match(source, /if can_delete and not dialog_view/);
    assert.match(source, /disabled title="\{\{ delete_blocker \}\}"/);
    assert.match(source, /if delete_blocker/);
    assert.match(source, /if is_superuser[^\n]+name="tenant_id"/);
    assert.match(source, /будет удалён безвозвратно вместе с его аналитикой/);
});

test('queued close from an earlier use does not dismiss a newly opened dialog', () => {
    const h = setup(); h.submit(h.form, h.button); h.cancel.fire('click');
    h.submit(h.form, h.button); h.dialog.fire('close');
    assert.equal(h.dialog.open, true); h.accept.fire('click'); assert.equal(h.form.requests, 1);
});

test('uiConfirm resolves true only on acceptance and fills the shared shell', async () => {
    const h = setup();
    const result = h.uiConfirm({ title: 'Удалить сообщение?', message: 'Без восстановления.', label: 'Удалить' });
    assert.equal(h.dialog.open, true);
    assert.equal(h.title.textContent, 'Удалить сообщение?');
    assert.equal(h.message.textContent, 'Без восстановления.');
    assert.equal(h.accept.textContent, 'Удалить');
    h.accept.fire('click');
    assert.equal(await result, true);
    assert.equal(h.dialog.open, false);
    assert.equal(h.document.body.style.overflow, 'auto');
});

test('uiConfirm resolves false on cancel and never replaces a pending action', async () => {
    const h = setup();
    const cancelled = h.uiConfirm({ title: 'Очистить историю?', message: '', label: 'Очистить' });
    h.cancel.fire('click');
    assert.equal(await cancelled, false);
    h.submit(h.form, h.button);
    assert.equal(await h.uiConfirm({ title: 'Other', message: '', label: 'Other' }), false);
    assert.equal(h.dialog.open, true);
    assert.equal(h.message.textContent, 'Delete #42?');
    h.cancel.fire('click');
    assert.equal(h.form.requests, undefined);
});

for (const options of [{ missing: true }, { broken: true }]) test(`uiConfirm fails closed when dialog unavailable: ${JSON.stringify(options)}`, async () => {
    const h = setup(options);
    assert.equal(typeof h.uiConfirm, 'function');
    assert.equal(await h.uiConfirm({ title: 'Delete?', message: 'Delete #42?' }), false);
    assert.equal(h.document.body.style.overflow, 'auto');
});

test('chat confirmations reuse the shared dialog shell instead of an inline bar', () => {
    const root = path.join(__dirname, '../../app/web/templates/web');
    const chat = fs.readFileSync(path.join(root, 'chat.html'), 'utf8');
    const js = fs.readFileSync(path.join(__dirname, '../../app/static/js/chat.js'), 'utf8');
    assert.doesNotMatch(chat, /performConfirmation/);
    assert.doesNotMatch(chat, /x-show="confirmation"/);
    assert.match(js, /requestConfirmation/);
    assert.match(js, /uiConfirm/);
    assert.doesNotMatch(js, /\bconfirm\s*\(/);
});

test('document-level Escape cancels even when focus moved outside the dialog', () => {
    const h = setup(); h.submit(h.form, h.button);
    const event = { key: 'Escape', preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
    h.document.keydown(event);
    assert.equal(event.prevented, true); assert.equal(event.stopped, true);
    assert.equal(h.dialog.open, false); assert.equal(h.form.requests, undefined);
    assert.equal(h.document.activeElement, h.button);
    const idle = { key: 'Escape', preventDefault() { throw Error('idle intercepted'); } };
    h.document.keydown(idle);
});

test('email confirmation requires exact typed value before a one-shot submit', () => {
    const h = setup();
    const input = { value: '' };
    h.form.dataset.confirmEmail = 'fixture@example.invalid';
    h.form.elements = { namedItem(name) { return name === 'confirmation' ? input : null; } };
    const original = h.form.requestSubmit.bind(h.form);
    h.form.requestSubmit = submitter => {
        assert.equal(input.value, 'fixture@example.invalid');
        original(submitter);
    };
    h.submit(h.form, h.button);
    assert.equal(h.emailField.hidden, false);
    assert.equal(h.accept.disabled, true);
    h.email.value = 'wrong@example.invalid'; h.email.oninput(); h.accept.fire('click');
    assert.equal(h.form.requests, undefined);
    h.email.value = 'fixture@example.invalid'; h.email.oninput(); h.accept.fire('click');
    assert.equal(h.form.requests, 1);
    assert.equal(input.value, '');
});
