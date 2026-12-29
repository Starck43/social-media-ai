/* The shared popover owns keyboard/selection. Only its option data is remote. */
document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-contact-merge-picker]').forEach(root => {
        const form = root.closest('form');
        const panel = root.querySelector('.shell-popover-panel');
        const search = panel?.querySelector('[data-picker-filter]');
        const trigger = root.querySelector('[data-popover-trigger]');
        const hidden = root.querySelector('[data-popover-value]');
        const empty = panel?.querySelector('[data-picker-empty]');
        const status = root.querySelector('[data-contact-search-status]');
        if (!form || !panel || !search || !trigger || !hidden || !empty) return;
        let timer, controller, sequence = 0, next = root.dataset.nextBefore || '';
        const more = document.createElement('button');
        more.type = 'button';
        more.className = 'ui-button ui-button-quiet';
        more.textContent = 'Искать дальше';
        more.hidden = !next;
        panel.append(more);

        function option(row) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.setAttribute('role', 'option');
            btn.dataset.popoverOption = String(row.id);
            btn.setAttribute('aria-selected', String(hidden.value === String(row.id)));
            const label = document.createElement('span');
            label.dataset.popoverOptionLabel = '';
            label.textContent = row.name + ' · №' + row.id + (row.created_on ? ' · ' + row.created_on : '');
            const mark = document.createElement('span');
            mark.className = 'shell-theme-check';
            mark.setAttribute('aria-hidden', 'true');
            mark.textContent = '✓';
            btn.append(label, mark);
            panel.insertBefore(btn, more);
        }

        async function load(cursor = '') {
            const generation = ++sequence;
            controller?.abort();
            controller = new AbortController();
            const params = new URLSearchParams({
                workspace_id: form.elements.workspace_id.value, _csrf: form.elements._csrf.value,
                query: search.value.trim().slice(0, 120),
            });
            if (cursor) params.set('before_id', cursor);
            more.disabled = true;
            panel.setAttribute('aria-busy', 'true');
            status.textContent = 'Загрузка контактов';
            try {
                const response = await fetch('/web/contacts/review/choices', {
                    method: 'POST', body: params, cache: 'no-store',
                    headers: {'Accept': 'application/json'}, signal: controller.signal,
                });
                if (!response.ok) throw new Error('unavailable');
                const page = await response.json();
                if (generation !== sequence) return;
                panel.querySelectorAll('[data-popover-option]').forEach(btn => btn.remove());
                for (const row of page.items) option(row);
                next = page.next_before_id || '';
                more.hidden = !next;
                empty.hidden = page.items.length !== 0;
                status.textContent = page.items.length ? 'Контактов найдено: ' + page.items.length : 'Нет совпадений в этой части списка';
            } catch (error) {
                if (generation !== sequence || error.name === 'AbortError') return;
                panel.querySelectorAll('[data-popover-option]').forEach(btn => btn.remove());
                next = '';
                more.hidden = true;
                status.textContent = 'Не удалось загрузить контакты. Повторите поиск.';
                empty.hidden = false;
            } finally {
                if (generation === sequence) {
                    more.disabled = false;
                    panel.removeAttribute('aria-busy');
                }
            }
        }

        search.maxLength = 120;
        search.addEventListener('input', () => {
            clearTimeout(timer);
            ++sequence;
            controller?.abort();
            panel.querySelectorAll('[data-popover-option]').forEach(btn => btn.remove());
            more.hidden = true;
            timer = setTimeout(() => load(), 250);
        });
        trigger.addEventListener('click', () => {
            if (!panel.hidden) {
                clearTimeout(timer);
                load();
            }
        });
        more.addEventListener('click', () => {
            if (next) load(next);
        });
    });
});
