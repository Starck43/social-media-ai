/* Shared text-only confirmation for ordinary forms and submitter overrides. */
(() => {
    const dialog = document.getElementById('ui-confirm');
    const emailField = dialog?.querySelector('[data-confirm-email-field]');
    const email = emailField?.querySelector('input');
    const approved = new WeakSet();
    let pending = null;

    // Compact connector commands close their menu before confirmation.
    // Restore the visible launcher rather than a now-hidden menu item.
    const visibleLauncher = element => element?.closest('[data-connector-menu]')?.querySelector('[data-popover-trigger]') || element;

    function dismiss(result = false) {
        if (!pending) return;
        const { focus, overflow, resolve } = pending;
        pending = null;
        if (email) email.value = '';
        if (dialog.open) dialog.close();
        document.body.style.overflow = overflow;
        resolve?.(result);
        if (focus?.isConnected) focus.focus();
    }

    function openDialog({ title, message, label, blocked = false }) {
        const accept = dialog.querySelector('[data-confirm-accept]');
        accept.hidden = blocked;
        const expected = pending?.form?.dataset.confirmEmail;
        if (emailField) emailField.hidden = !expected;
        accept.disabled = blocked || Boolean(expected);
        if (expected) {
            if (!email) return dismiss();
            email.value = '';
            email.oninput = () => { accept.disabled = blocked || email.value !== expected; };
        }
        document.getElementById('ui-confirm-title').textContent = title || 'Подтвердить действие?';
        document.getElementById('ui-confirm-message').textContent = message || '';
        dialog.querySelector('[data-confirm-accept]').textContent = label || 'Подтвердить';
        dialog.showModal();
        document.body.style.overflow = 'hidden';
        if (expected) email.focus();
        else dialog.querySelector('[data-confirm-cancel]').focus();
    }

    // Capture before Alpine/HTMX submit handlers set busy state or issue requests.
    document.addEventListener('submit', async (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement)) return;
        if (approved.delete(form)) return;
        const submitter = event.submitter;
        const source = submitter?.hasAttribute('data-confirm') ? submitter : form;
        if (!source.hasAttribute('data-confirm')) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        // Never replace a pending action or fall back to a destructive submit.
        if (pending || !dialog || typeof dialog.showModal !== 'function') return;
        pending = {
            form, submitter,
            focus: visibleLauncher(submitter || document.activeElement),
            overflow: document.body.style.overflow,
        };
        const active = pending;
        try {
            let message = source.dataset.confirm;
            if (source.hasAttribute('data-source-review')) {
                const input = form.elements.namedItem('confirmation');
                const url = new URL(source.dataset.sourceReview, location.href);
                if (!input || url.origin !== location.origin) throw new Error();
                input.value = '';
                const response = await fetch(url, {
                    method: 'POST', credentials: 'same-origin', cache: 'no-store',
                    body: new FormData(form), redirect: 'error',
                });
                const review = await response.json();
                if (pending !== active) return;
                if (!form.isConnected) return dismiss();
                if (!response.ok || !review.confirmation || !review.message) {
                    return openDialog({
                        title: 'Удаление недоступно',
                        message: review.error || 'Обновите страницу и повторите проверку.',
                        blocked: true,
                    });
                }
                active.confirmation = review.confirmation;
                message += ' ' + review.message;
            }
            openDialog({
                title: source.dataset.confirmTitle,
                message,
                label: source.dataset.confirmLabel,
            });
        } catch (error) {
            if (pending !== active) return;
            if (source.hasAttribute('data-source-review') && form.isConnected && !dialog.open) {
                try {
                    return openDialog({ title: 'Удаление недоступно',
                        message: 'Не удалось проверить связи источника. Повторите попытку.', blocked: true });
                } catch (_) { /* unavailable dialog: never submit */ }
            }
            dismiss();
        }
    }, true);

    // Programmatic twin of the form flow for click-driven actions (e.g. chat
    // message deletion): resolves true only on explicit acceptance, false on
    // cancel/Escape/backdrop or when the dialog is unavailable (fail closed).
    globalThis.uiConfirm = ({ title, message, label } = {}) => new Promise((resolve) => {
        if (!dialog || pending || typeof dialog.showModal !== 'function') {
            resolve(false);
            return;
        }
        pending = {
            focus: visibleLauncher(document.activeElement),
            overflow: document.body.style.overflow,
            resolve,
        };
        try {
            openDialog({ title, message, label });
        } catch (error) {
            dismiss();
        }
    });

    if (!dialog) return;
    dialog.querySelector('[data-confirm-cancel]').addEventListener('click', () => dismiss());
    dialog.addEventListener('cancel', (event) => {
        // Keep Escape inside this dialog, not an Alpine editor behind it.
        event.preventDefault();
        event.stopPropagation();
        dismiss();
    });
    // Native dialog focus may move to browser chrome at a Tab boundary. Capture
    // Escape even then, before Alpine window handlers close the editor behind it.
    document.addEventListener('keydown', (event) => {
        if (!dialog.open || event.key !== 'Escape') return;
        event.preventDefault();
        event.stopImmediatePropagation();
        dismiss();
    }, true);
    dialog.addEventListener('close', () => {
        // A queued close event from the previous use must not dismiss a new one.
        if (!dialog.open) dismiss();
    });
    dialog.addEventListener('click', (event) => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right ||
            event.clientY < rect.top || event.clientY > rect.bottom) dismiss();
    });
    dialog.querySelector('[data-confirm-accept]').addEventListener('click', () => {
        if (!pending || !dialog.open || dialog.querySelector('[data-confirm-accept]').disabled) return;
        if (pending.form?.dataset.confirmEmail) {
            if (!email || email.value !== pending.form.dataset.confirmEmail) return;
            pending.confirmation = email.value;
        }
        const { form, submitter, resolve, confirmation } = pending;
        dismiss(true);
        if (resolve) return;
        if (!form.isConnected || (submitter && (!submitter.isConnected || submitter.disabled || submitter.form !== form))) return;
        // requestSubmit keeps validation, formaction, formnovalidate and button values.
        // This one-shot bypass is consumed synchronously by the replayed submit event.
        const input = confirmation && form.elements.namedItem('confirmation');
        if (confirmation && !input) return;
        if (input) input.value = confirmation;
        approved.add(form);
        try {
            if (submitter) form.requestSubmit(submitter);
            else form.requestSubmit();
        } finally {
            approved.delete(form);
            if (input) input.value = '';
        }
    });
})();
