/* A progressive view over the already-authorized, paginated provider rows.
   The source list remains available without JavaScript and exposes failures.
   All dates arrive precomputed in the tenant's zone; the browser does no time math. */
(() => {
    const calendar = document.querySelector('[data-task-calendar]');
    if (!calendar) return;
    const grid = calendar.querySelector('[data-calendar-grid]');
    const heading = calendar.querySelector('[data-calendar-month]');
    const modalDialog = document.querySelector('[data-calendar-task-dialog]');
    const modalList = modalDialog ? modalDialog.querySelector('[data-calendar-modal-list]') : null;
    const modalHeading = modalDialog ? modalDialog.querySelector('[data-calendar-modal-heading]') : null;
    const dayPanel = document.querySelector('[data-calendar-day-panel]');
    const dayPanelTitle = dayPanel ? dayPanel.querySelector('[data-calendar-day-title]') : null;
    const dayPanelCount = dayPanel ? dayPanel.querySelector('[data-calendar-day-count]') : null;
    const dayPanelList = dayPanel ? dayPanel.querySelector('[data-calendar-day-list]') : null;
    const dayPanelEmpty = dayPanel ? dayPanel.querySelector('[data-calendar-day-empty]') : null;
    let modalOpener = null;
    let selectedIso = '';

    const rawEntries = [];
    document.querySelectorAll('[data-calendar-provider]').forEach(provider => {
        if (provider.dataset.calendarGridEligible === 'false') return;
        provider.querySelectorAll('[data-calendar-item]').forEach(row => {
            const titleNode = row.querySelector('[data-calendar-link], [data-calendar-title]');
            const date = row.dataset.date;
            if (!titleNode || !/^\d{4}-\d{2}-\d{2}$/.test(date || '')) return;
            rawEntries.push({
                date,
                time: row.dataset.time || '',
                title: titleNode.textContent.trim(),
                href: titleNode.getAttribute('href'),
                cardId: row.dataset.calendarCardId || titleNode.dataset.calendarCardId || '',
                kind: provider.dataset.calendarProvider,
                taskKind: row.dataset.taskKind || '',
                kindLabel: row.dataset.kind || '',
                status: row.dataset.status || '',
                statusLabel: row.dataset.statusLabel || '',
                priority: row.dataset.priority || '',
                priorityLabel: row.dataset.priorityLabel || '',
                overdue: row.dataset.overdue === 'true',
            });
        });
    });

    // Dedupe same canonical task on the same date (prefer deadline/completion over scheduled run).
    const seenTaskDate = new Map();
    const entries = [];
    const entryWeight = (e) => {
        if (e.taskKind === 'completed' || e.taskKind === 'cancelled') return 4;
        if (e.taskKind === 'deadline' || e.taskKind === 'commitment_deadline') return 3;
        if (e.taskKind === 'run') return 1;
        return 2;
    };
    rawEntries.forEach(entry => {
        if (entry.kind === 'planner' && entry.cardId) {
            const key = `${entry.cardId}:${entry.date}`;
            const prev = seenTaskDate.get(key);
            if (prev) {
                if (entryWeight(entry) > entryWeight(prev.entry)) {
                    entries[prev.idx] = entry;
                    prev.entry = entry;
                }
                return;
            }
            seenTaskDate.set(key, { idx: entries.length, entry });
        }
        entries.push(entry);
    });

    const dotTone = (entry) => {
        if (entry.kind === 'event') return 'event';
        if (entry.status === 'done' || entry.taskKind === 'completed') return 'done';
        if (entry.status === 'cancelled' || entry.taskKind === 'cancelled') return 'cancelled';
        if (entry.overdue) return 'overdue';
        if (entry.priority === 'critical') return 'critical';
        if (entry.priority === 'high') return 'high';
        if (entry.priority === 'low') return 'low';
        return 'medium';
    };

    const pluralTasks = (n) => {
        const mod10 = n % 10;
        const mod100 = n % 100;
        if (mod10 === 1 && mod100 !== 11) return `${n} задача`;
        if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return `${n} задачи`;
        return `${n} задач`;
    };

    const months = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
        'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'];
    const monthNames = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
        'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'];
    const current = calendar.dataset.today;
    const [todayYear, todayMonth] = current.split('-').map(Number);
    let year = Number(calendar.dataset.year);
    let month = Number(calendar.dataset.month) - 1;
    const pad = n => String(n).padStart(2, '0');

    const byDate = new Map();
    entries.forEach(entry => {
        if (!byDate.has(entry.date)) byDate.set(entry.date, []);
        byDate.get(entry.date).push(entry);
    });

    const MAX_DESKTOP_ENTRIES = 3;

    const formatDayLabel = (iso) => {
        const [yyyy, mm, dd] = iso.split('-').map(Number);
        const dateLabel = `${dd} ${months[mm - 1]} ${yyyy}`;
        return iso === current ? `Сегодня · ${dateLabel}` : dateLabel;
    };

    const renderDayPanel = (iso) => {
        if (!dayPanel || !dayPanelList || !iso) return;
        const dayEntries = byDate.get(iso) || [];
        selectedIso = iso;
        grid.querySelectorAll('.task-calendar-day.is-selected').forEach(el => {
            el.classList.remove('is-selected');
            el.removeAttribute('data-selected');
        });
        const activeCell = grid.querySelector(`.task-calendar-day[data-day-iso="${iso}"]`);
        if (activeCell) {
            activeCell.classList.add('is-selected');
            activeCell.dataset.selected = 'true';
        }
        if (dayPanelTitle) dayPanelTitle.textContent = formatDayLabel(iso);
        if (dayPanelCount) dayPanelCount.textContent = String(dayEntries.length);
        dayPanelList.replaceChildren();
        dayEntries.forEach(entry => {
            const li = document.createElement('li');
            const tone = dotTone(entry);
            li.className = `task-calendar-day-item${tone === 'done' ? ' is-done' : ''}${tone === 'cancelled' ? ' is-cancelled' : ''}`;
            const dot = document.createElement('span');
            dot.className = `task-cal-dot task-cal-dot--${tone}`;
            dot.setAttribute('aria-hidden', 'true');
            const body = document.createElement('div');
            body.className = 'task-calendar-day-item-body';
            const titleEl = entry.href ? document.createElement('a') : document.createElement('span');
            titleEl.className = 'task-calendar-day-item-title';
            titleEl.textContent = entry.title;
            if (entry.href) {
                titleEl.href = entry.href;
                if (entry.cardId) {
                    titleEl.setAttribute('data-unified-task-editor', '');
                    titleEl.setAttribute('data-unified-task-title', entry.title);
                }
            }
            const metaParts = [];
            if (entry.statusLabel) metaParts.push(entry.statusLabel);
            if (entry.overdue && tone === 'overdue') metaParts.push('Просрочена');
            if (entry.priorityLabel) metaParts.push(entry.priorityLabel);
            if (entry.time) metaParts.push(entry.time);
            if (entry.kindLabel && !metaParts.includes(entry.kindLabel)) metaParts.push(entry.kindLabel);
            const meta = document.createElement('div');
            meta.className = 'task-calendar-day-item-meta';
            meta.textContent = metaParts.join(' · ');
            body.append(titleEl);
            if (metaParts.length) body.append(meta);
            li.append(dot, body);
            dayPanelList.append(li);
        });
        dayPanelList.hidden = !dayEntries.length;
        if (dayPanelEmpty) dayPanelEmpty.hidden = Boolean(dayEntries.length);
        dayPanel.hidden = false;
    };

    const draw = () => {
        heading.textContent = `${monthNames[month]} ${year}`;
        grid.replaceChildren();
        ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'].forEach(label => {
            const day = document.createElement('div');
            day.className = 'task-calendar-weekday';
            day.setAttribute('aria-hidden', 'true');
            day.textContent = label;
            grid.append(day);
        });
        const first = new Date(Date.UTC(year, month, 1));
        const start = (first.getUTCDay() + 6) % 7;
        const count = new Date(Date.UTC(year, month + 1, 0)).getUTCDate();
        const cells = Math.ceil((start + count) / 7) * 7;
        for (let i = 0; i < cells; i++) {
            const date = new Date(Date.UTC(year, month, i - start + 1));
            const iso = `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}`;
            const dayEntries = byDate.get(iso) || [];
            const cell = document.createElement('div');
            cell.className = 'task-calendar-day';
            cell.dataset.dayIso = iso;
            cell.setAttribute('role', 'listitem');
            const accessibleDate = `${date.getUTCDate()} ${months[date.getUTCMonth()]} ${date.getUTCFullYear()}`;
            cell.setAttribute(
                'aria-label',
                dayEntries.length ? `${accessibleDate} — ${pluralTasks(dayEntries.length)}` : accessibleDate
            );
            if (date.getUTCMonth() !== month) cell.classList.add('is-outside');
            if (iso === current) {
                cell.classList.add('is-today');
                cell.setAttribute('aria-current', 'date');
            }
            if (iso === selectedIso) {
                cell.classList.add('is-selected');
                cell.dataset.selected = 'true';
            }
            if (dayEntries.length) cell.classList.add('has-entries');
            if (date.getUTCMonth() === month || dayEntries.length) cell.tabIndex = 0;
            const number = document.createElement('time');
            number.className = 'task-calendar-day-num';
            number.dateTime = iso;
            number.setAttribute('aria-hidden', 'true');
            number.textContent = date.getUTCDate();
            cell.append(number);

            if (dayEntries.length) {
                const dots = document.createElement('div');
                dots.className = 'task-calendar-dots';
                dots.setAttribute('aria-hidden', 'true');
                dayEntries.forEach(entry => {
                    const dot = document.createElement('span');
                    dot.className = `task-cal-dot task-cal-dot--${dotTone(entry)}`;
                    dots.append(dot);
                });
                cell.append(dots);

                const listWrap = document.createElement('div');
                listWrap.className = 'task-calendar-day-entries';
                dayEntries.slice(0, MAX_DESKTOP_ENTRIES).forEach(entry => {
                    const tone = dotTone(entry);
                    const entryNode = entry.href ? document.createElement('a') : document.createElement('span');
                    if (entry.href) entryNode.href = entry.href;
                    if (entry.cardId) entryNode.dataset.calendarCardId = entry.cardId;
                    entryNode.className = `task-calendar-entry task-calendar-entry--${entry.kind} task-calendar-entry--${tone}`;
                    const dot = document.createElement('span');
                    dot.className = `task-cal-dot task-cal-dot--${tone}`;
                    dot.setAttribute('aria-hidden', 'true');
                    const text = document.createElement('span');
                    text.className = 'task-calendar-entry-text';
                    text.textContent = `${entry.time ? entry.time + ' ' : ''}${entry.title}`;
                    entryNode.append(dot, text);
                    entryNode.title = entry.kindLabel ? `${entry.kindLabel}: ${entry.title}` : entry.title;
                    entryNode.setAttribute('aria-label', `${entry.title}, ${accessibleDate}${entry.time ? ', ' + entry.time : ''}${entry.kindLabel ? ', ' + entry.kindLabel : ''}`);
                    listWrap.append(entryNode);
                });
                if (dayEntries.length > MAX_DESKTOP_ENTRIES) {
                    const moreBtn = document.createElement('button');
                    moreBtn.type = 'button';
                    moreBtn.className = 'task-calendar-more';
                    moreBtn.textContent = `+${dayEntries.length - MAX_DESKTOP_ENTRIES} ещё`;
                    listWrap.append(moreBtn);
                }
                cell.append(listWrap);
            }
            grid.append(cell);
        }
    };

    const navigate = (targetYear, targetMonth) => {
        if (targetYear < 1900 || targetYear > 2099) return;
        const url = new URL(window.location.href);
        const kept = new URLSearchParams();
        ['scope', 'status', 'priority'].forEach(param => {
            const val = url.searchParams.get(param);
            if (val) kept.set(param, val);
        });
        kept.set('year', targetYear);
        kept.set('month', targetMonth + 1);
        url.search = kept.toString();
        window.location.assign(url);
    };

    const shift = amount => {
        const next = new Date(Date.UTC(year, month + amount, 1));
        navigate(next.getUTCFullYear(), next.getUTCMonth());
    };

    const openTaskModal = (cardId, titleText, triggerEl) => {
        if (!modalDialog || !modalList || typeof modalDialog.showModal !== 'function') return false;
        const tpl = document.querySelector(`template[data-calendar-card-template="${CSS.escape(String(cardId))}"]`);
        if (!tpl) return false;
        modalOpener = triggerEl || document.activeElement;
        if (modalHeading) {
            modalHeading.textContent = titleText || 'Карточка задачи';
        }
        modalList.replaceChildren(tpl.content.cloneNode(true));
        modalList.dispatchEvent(new CustomEvent('shell:popover-mount', { bubbles: true }));
        if (!modalDialog.open) {
            modalDialog.showModal();
        }
        return true;
    };

    if (modalDialog) {
        modalDialog.addEventListener('close', () => {
            modalList?.replaceChildren();
            if (modalOpener && modalOpener.isConnected) {
                modalOpener.focus();
            }
            modalOpener = null;
        });
    }

    const triggerDay = (cell) => {
        const iso = cell?.dataset.dayIso;
        if (!iso) return;
        renderDayPanel(iso);
    };

    grid.addEventListener('click', event => {
        const entryLink = event.target.closest('a.task-calendar-entry[data-calendar-card-id]');
        if (entryLink && window.innerWidth > 640) {
            if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
                return;
            }
            const cardId = entryLink.dataset.calendarCardId;
            if (cardId && openTaskModal(cardId, entryLink.getAttribute('title') || entryLink.textContent.trim(), entryLink)) {
                event.preventDefault();
                return;
            }
        }
        const cell = event.target.closest('.task-calendar-day[data-day-iso]');
        if (cell) {
            triggerDay(cell);
        }
    });

    grid.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const cell = event.target.closest('.task-calendar-day[data-day-iso]');
        if (cell && event.target === cell) {
            event.preventDefault();
            triggerDay(cell);
        }
    });

    calendar.querySelector('[data-calendar-prev]').addEventListener('click', () => shift(-1));
    calendar.querySelector('[data-calendar-next]').addEventListener('click', () => shift(1));
    calendar.querySelector('[data-calendar-today]').addEventListener('click', () => navigate(todayYear, todayMonth - 1));
    draw();
    if (year === todayYear && month === todayMonth - 1) {
        renderDayPanel(current);
    }
    calendar.hidden = false;
})();
