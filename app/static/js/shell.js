/* Shell UI state is local presentation only; the server owns all permissions. */
(function () {
    'use strict';
    const key = 'app.sidebar.collapsed';
    try { document.documentElement.dataset.sidebarCollapsed = String(localStorage.getItem(key) === 'true'); }
    catch (_) { document.documentElement.dataset.sidebarCollapsed = 'false'; }
    document.addEventListener('DOMContentLoaded', () => {
        const triggers = document.querySelectorAll('[data-sidebar-collapse]');
        const sync = () => triggers.forEach(button => {
            const collapsed = document.documentElement.dataset.sidebarCollapsed === 'true';
            button.setAttribute('aria-expanded', String(!collapsed));
            button.setAttribute('aria-label', collapsed ? 'Развернуть навигацию' : 'Свернуть навигацию');
        });
        triggers.forEach(button => button.addEventListener('click', () => {
            const value = String(document.documentElement.dataset.sidebarCollapsed !== 'true');
            document.documentElement.dataset.sidebarCollapsed = value;
            try { localStorage.setItem(key, value); } catch (_) { /* storage may be disabled */ }
            sync();
        }));
        sync();
        requestAnimationFrame(() => requestAnimationFrame(() => {
            document.documentElement.dataset.shellMotion = 'ready';
        }));
        window.addEventListener('storage', event => {
            if (event.key === key) { document.documentElement.dataset.sidebarCollapsed = String(event.newValue === 'true'); sync(); }
        });
        const closePopover = (popover, focus = false) => {
            popover.querySelector('[data-popover-trigger]').setAttribute('aria-expanded', 'false');
            popover.querySelector('.shell-popover-panel').hidden = true;
            if (popover.classList.contains('shell-account')) {
                const switcher = popover.querySelector('.shell-workspace-switcher[open]');
                if (switcher) switcher.open = false;
            }
            if (popover.hasAttribute('data-connector-menu')) {
                popover.querySelectorAll('[data-connector-submenu]').forEach(toggle => toggle.setAttribute('aria-expanded', 'false'));
                popover.querySelectorAll('[data-connector-options]').forEach(options => options.hidden = true);
            }
            if (focus) popover.querySelector('[data-popover-trigger]').focus({preventScroll: true});
        };
        const initializedPopovers = new WeakSet();
        const usable = el => Boolean(el && !el.disabled && !el.closest('[hidden], [inert]') && el.getClientRects().length);
        // One option list for both entry and movement: only select options that
        // are visible, enabled and in the focus order (never hidden/inert ones).
        const selectOptions = panel => Array.from(panel.querySelectorAll(
            panel.parentElement?.hasAttribute('data-popover-commands') ? '[role="menuitem"], [role="menuitemradio"]' : '[data-popover-option]'
        ))
            .filter(option => option.tabIndex >= 0 && usable(option));
        // Keyboard navigation shared by popover-select option lists; Tab and
        // Escape keep their native/overlay meaning. The trigger has its own
        // handler and stops its events, so only real option events land here.
        const moveOptions = (event, panel) => {
            if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
            // Never hijack typing inside an editable control.
            if (event.target.closest?.('input:not([type="hidden"]), textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
            event.preventDefault();
            const options = selectOptions(panel);
            if (!options.length) return;
            const current = options.indexOf(document.activeElement);
            const selected = options.findIndex(option => option.getAttribute('aria-selected') === 'true');
            let next;
            if (event.key === 'Home') next = 0;
            else if (event.key === 'End') next = options.length - 1;
            else if (current < 0) next = selected >= 0 ? selected : (event.key === 'ArrowUp' ? options.length - 1 : 0);
            else next = (current + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
            options[next].focus();
        };
        const initPopovers = (root = document) => {
            const popovers = Array.from((root || document).querySelectorAll?.('[data-shell-popover]') || []);
            if (root?.matches?.('[data-shell-popover]')) popovers.unshift(root);
            popovers.forEach(popover => {
                if (initializedPopovers.has(popover)) return;
                initializedPopovers.add(popover);
                const trigger = popover.querySelector('[data-popover-trigger]');
                const panel = popover.querySelector('.shell-popover-panel');
                if (!panel || !trigger) return;
                const search = panel.querySelector('[data-picker-filter]');
                if (search) {
                    const options = [...panel.querySelectorAll('[data-popover-option], [data-member-option]')];
                    function filterOptions() {
                        const text = search.value.trim().toLocaleLowerCase();
                        for (const option of options) {
                            option.hidden = !option.textContent.toLocaleLowerCase().includes(text);
                        }
                        panel.querySelector('[data-picker-empty]').hidden = options.some(option => !option.hidden);
                    }
                    search.addEventListener('input', filterOptions);
                    search.addEventListener('keydown', event => {
                        if (event.key === 'Enter') event.preventDefault();
                        if (event.key === 'ArrowDown') {
                            event.preventDefault();
                            panel.querySelector('[data-popover-option]:not([hidden]), [data-member-option]:not([hidden]) input')?.focus();
                        }
                    });
                    trigger.addEventListener('click', () => {
                        if (!panel.hidden) return;
                        search.value = '';
                        filterOptions();
                        queueMicrotask(() => { if (!panel.hidden) search.focus(); });
                    });
                    const summary = trigger.querySelector('[data-member-summary]');
                    if (summary) {
                        const placeholder = summary.dataset.placeholder || 'Выбрать';
                        const inlineChips = summary.dataset.inlineChips === '1';
                        const refresh = () => {
                            const checked = options.filter(row => row.querySelector('input:checked:not(:disabled)'));
                            if (inlineChips) {
                                summary.textContent = checked.length > 0 ? 'Добавить' : placeholder;
                                return;
                            }
                            const firstLabel = checked[0]?.querySelector('[data-member-name]')?.textContent.trim()
                                || checked[0]?.textContent.trim();
                            summary.textContent = checked.length > 1 ? 'Выбрано: ' + checked.length :
                                firstLabel || placeholder;
                        };
                        panel.addEventListener('change', refresh);
                        popover.addEventListener('members:refresh', refresh);
                        refresh();
                    }
                }
                const connectorMenu = popover.hasAttribute('data-connector-menu');
                const placeConnectorMenu = () => {
                    if (!connectorMenu || panel.hidden) return;
                    const rect = trigger.getBoundingClientRect();
                    const bounds = popover.closest('dialog[open]')?.getBoundingClientRect();
                    const top = Math.max(8, (bounds?.top ?? 0) + 8);
                    const bottom = Math.min(innerHeight - 8, (bounds?.bottom ?? innerHeight) - 8);
                    const left = Math.max(8, (bounds?.left ?? 0) + 8);
                    const right = Math.min(innerWidth - 8, (bounds?.right ?? innerWidth) - 8);
                    panel.style.maxWidth = Math.max(0, right - left) + 'px';
                    const width = panel.getBoundingClientRect().width;
                    panel.style.left = Math.max(left, Math.min(rect.right - width, right - width)) + 'px';
                    const above = Math.max(0, rect.top - top - 4);
                    const below = Math.max(0, bottom - rect.bottom - 4);
                    const desired = Math.min(panel.scrollHeight + 2, 320);
                    const upwards = below < desired && above > below;
                    if (rect.bottom < top || rect.top > bottom) {
                        closePopover(popover);
                        return;
                    }
                    // Prefer an anchored menu. If neither side has room, shift
                    // the panel over the row instead of clipping the commands.
                    const height = Math.min(desired, Math.max(0, bottom - top));
                    panel.style.maxHeight = height + 'px';
                    const actual = panel.getBoundingClientRect().height;
                    panel.style.top = Math.max(top, Math.min(upwards ? rect.top - 4 - actual : rect.bottom + 4, bottom - actual)) + 'px';
                };
                if (connectorMenu) popover.addEventListener('connector-menu:position', placeConnectorMenu);
                let timer, openedByHover = false;
                const open = (fromHover = false) => {
                    if (panel.hidden) openedByHover = fromHover;
                    clearTimeout(timer);
                    document.querySelectorAll('[data-shell-popover]').forEach(other => { if (other !== popover) closePopover(other); });
                    panel.hidden = false;
                    if (connectorMenu) placeConnectorMenu();
                    else if (popover.matches('[data-popover-select], [data-member-picker], [data-popover-commands]')) {
                        // Keep option/command lists inside both the viewport and a scrolling dialog.
                        const rect = trigger.getBoundingClientRect();
                        const dialog = popover.closest('dialog:modal, [role="dialog"]')?.getBoundingClientRect();
                        const top = Math.max(8, dialog ? dialog.top + 8 : 8);
                        const bottom = Math.min(innerHeight - 8, dialog ? dialog.bottom - 8 : innerHeight - 8);
                        const leftBound = Math.max(8, dialog ? dialog.left + 8 : 8);
                        const rightBound = Math.min(innerWidth - 8, dialog ? dialog.right - 8 : innerWidth - 8);
                        const above = Math.max(0, rect.top - top - 4);
                        const below = Math.max(0, bottom - rect.bottom - 4);
                        const upwards = below < Math.min(panel.scrollHeight, 320) && above > below;
                        panel.style.top = upwards ? 'auto' : 'calc(100% + 4px)';
                        panel.style.bottom = upwards ? 'calc(100% + 4px)' : 'auto';
                        panel.style.maxHeight = Math.max(44, Math.min(320, innerHeight / 2, upwards ? above : below)) + 'px';

                        panel.style.left = '0';
                        panel.style.right = 'auto';
                        const maxWidth = Math.max(120, rightBound - leftBound);
                        panel.style.maxWidth = `${maxWidth}px`;
                        const panelWidth = Math.min(panel.getBoundingClientRect().width || panel.offsetWidth || 0, maxWidth);
                        if (panelWidth > 0) {
                            const fitsLeftAligned = rect.left + panelWidth <= rightBound;
                            const fitsRightAligned = rect.right - panelWidth >= leftBound;
                            if (fitsRightAligned && !fitsLeftAligned) {
                                panel.style.left = 'auto';
                                panel.style.right = '0';
                            } else if (fitsLeftAligned && !fitsRightAligned) {
                                panel.style.left = '0';
                                panel.style.right = 'auto';
                            } else if (rect.left > innerWidth / 2 && fitsRightAligned) {
                                panel.style.left = 'auto';
                                panel.style.right = '0';
                            }
                            const pr = panel.getBoundingClientRect();
                            const popLeft = popover.getBoundingClientRect().left;
                            if (pr.left < leftBound) {
                                panel.style.left = `${leftBound - popLeft}px`;
                                panel.style.right = 'auto';
                            } else if (pr.right > rightBound) {
                                panel.style.left = `${rightBound - panelWidth - popLeft}px`;
                                panel.style.right = 'auto';
                            }
                        }
                    }
                    trigger.setAttribute('aria-expanded', 'true');
                };
                trigger.addEventListener('click', event => {
                    if (panel.hidden) {
                        open();
                        if (!event.detail && popover.hasAttribute('data-popover-commands')) selectOptions(panel)[0]?.focus();
                    } else if (openedByHover) openedByHover = false;
                    else closePopover(popover);
                });
                trigger.addEventListener('keydown', event => {
                    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
                    event.preventDefault();
                    // The event bubbles to the popover's own option handler;
                    // stopping it here keeps one key press to one focus move.
                    event.stopPropagation();
                    if (panel.hidden) open();
                    if (popover.matches('[data-popover-select], [data-popover-commands]')) {
                        const options = selectOptions(panel);
                        const selected = options.find(option => option.getAttribute('aria-selected') === 'true');
                        const target = event.key === 'ArrowDown'
                            ? (selected || options[0])
                            : (selected || options[options.length - 1]);
                        target?.focus();
                    } else {
                        panel.querySelector('input[type="search"], a, button')?.focus();
                    }
                });
                popover.addEventListener('keydown', event => {
                    if (event.key === 'Escape' && !panel.hidden) {
                        event.preventDefault();
                        event.stopPropagation();
                        const submenu = connectorMenu && event.target.closest('[data-connector-options]');
                        if (submenu) {
                            submenu.hidden = true;
                            const toggle = submenu.previousElementSibling;
                            toggle.setAttribute('aria-expanded', 'false');
                            placeConnectorMenu();
                            toggle.focus({preventScroll: true});
                            return;
                        }
                        const switcher = panel.querySelector('.shell-workspace-switcher[open]');
                        if (switcher) {
                            switcher.open = false;
                            switcher.querySelector('summary').focus();
                        } else closePopover(popover, true);
                        return;
                    }
                    if (panel.hidden || !popover.matches('[data-popover-select], [data-popover-commands]')) return;
                    if (event.target === trigger || event.target === search) return;
                    moveOptions(event, panel);
                });
                popover.addEventListener('focusout', event => {
                    if (event.relatedTarget && popover.contains(event.relatedTarget)) return;
                    setTimeout(() => {
                        // WebKit does not focus a <button> on click: the trigger
                        // blurs with relatedTarget=null while the pointer is still
                        // over the panel about to click an option. Closing on the
                        // next tick would hide the panel before that click lands
                        // (the keyboard-opened model picker then kept its old
                        // value). A hovering pointer means the click is pending.
                        if (!popover.contains(document.activeElement) && !popover.matches(':hover')) {
                            closePopover(popover);
                        }
                    }, 0);
                });
                if (popover.hasAttribute('data-hover-popover')) {
                    popover.addEventListener('pointerenter', event => {
                        if (popover.closest('.shell-sidebar') && event.pointerType === 'mouse' && matchMedia('(hover: hover)').matches) open(true);
                    });
                    popover.addEventListener('pointerleave', () => {
                        timer = setTimeout(() => { if (!popover.contains(document.activeElement)) closePopover(popover); }, 180);
                    });
                }
                panel.querySelectorAll('[data-theme-choice]').forEach(choice => choice.addEventListener('click', () => closePopover(popover, true)));
                // Popover-select options (model pickers, selectors): delegated on `panel`
                // so dynamically filtered/rebuilt option lists stay interactive without re-init.
                panel.addEventListener('click', event => {
                    if (connectorMenu) {
                        const toggle = event.target.closest('[data-connector-submenu]');
                        if (toggle) {
                            const submenu = toggle.nextElementSibling;
                            submenu.hidden = !submenu.hidden;
                            toggle.setAttribute('aria-expanded', String(!submenu.hidden));
                            placeConnectorMenu();
                            if (!submenu.hidden && !event.detail) submenu.querySelector('[aria-checked="true"], [role="menuitemradio"]')?.focus({preventScroll: true});
                            return;
                        }
                        const option = event.target.closest('[data-connector-option]');
                        if (option) {
                            const field = option.closest('[data-connector-access]')?.querySelector('[data-popover-value]');
                            const value = option.dataset.popoverOption;
                            closePopover(popover, true);
                            if (field && field.value !== value) {
                                field.value = value;
                                field.dispatchEvent(new Event('change', {bubbles: true}));
                            }
                            return;
                        }
                        if (event.target.closest('[data-connector-edit]')) {
                            const editor = popover.closest('.connector-row')?.querySelector('[data-connector-editor]');
                            closePopover(popover, true);
                            if (editor) {
                                editor.hidden = false;
                                editor.open = true;
                                editor.querySelector('input:not([type="hidden"]), summary')?.focus();
                                if (!editor.dataset.connectorEditorMounted) {
                                    editor.dataset.connectorEditorMounted = 'true';
                                    editor.addEventListener('toggle', () => {
                                        if (!editor.open) {
                                            editor.hidden = true;
                                            trigger.focus({preventScroll: true});
                                        }
                                    });
                                }
                            }
                            return;
                        }
                    }
                    if (popover.hasAttribute('data-popover-commands') && event.target.closest?.('[role="menuitem"]')) {
                        closePopover(popover, true); // Keep the selected link's native action.
                        return;
                    }
                    const option = event.target.closest?.('[data-popover-option]');
                    if (!option || !panel.contains(option)) return;
                    const value = option.dataset.popoverOption || '';
                    const hidden = popover.querySelector('[data-popover-value]');
                    if (hidden) {
                        hidden.value = value;
                        hidden.dispatchEvent(new Event('input', { bubbles: true }));
                        hidden.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                    const label = popover.querySelector('[data-popover-label]');
                    const optLabel = option.querySelector('[data-popover-option-label]') || option.querySelector('span');
                    if (label) label.textContent = optLabel?.textContent || value;
                    panel.querySelectorAll('[data-popover-option]').forEach(other => other.setAttribute('aria-selected', String(other === option)));
                    closePopover(popover, true);
                });
            });
        };
        const initializedSourceForms = new WeakSet();
        const syncPopoverAllowed = (fieldEl, allowedValues, preservedValue) => {
            if (!fieldEl) return;
            const popover = fieldEl.querySelector('[data-popover-select]');
            const hiddenInput = popover?.querySelector('[data-popover-value]');
            const labelEl = popover?.querySelector('[data-popover-label]');
            if (!popover || !hiddenInput) return;
            const options = Array.from(popover.querySelectorAll('[data-popover-option]'));
            const allowedSet = Array.isArray(allowedValues)
                ? new Set(allowedValues.map(String))
                : null;
            if (allowedSet && preservedValue) allowedSet.add(String(preservedValue));
            const visible = [];
            for (const option of options) {
                const ok = !allowedSet || allowedSet.has(option.dataset.popoverOption || '');
                option.disabled = !ok;
                option.hidden = !ok;
                option.setAttribute('aria-hidden', ok ? 'false' : 'true');
                if (ok) visible.push(option);
            }
            const current = hiddenInput.value || '';
            if (!visible.some(opt => (opt.dataset.popoverOption || '') === current) && visible.length) {
                const fallback = visible[0];
                const nextVal = fallback.dataset.popoverOption || '';
                hiddenInput.value = nextVal;
                const optLabel = fallback.querySelector('[data-popover-option-label]') || fallback.querySelector('span');
                if (labelEl) labelEl.textContent = optLabel?.textContent || nextVal;
                options.forEach(opt => opt.setAttribute('aria-selected', String(opt === fallback)));
            }
        };
        const initSourceSettingsForms = (root = document) => {
            const forms = Array.from((root || document).querySelectorAll?.('[data-source-settings-form]') || []);
            if (root?.matches?.('[data-source-settings-form]')) forms.unshift(root);
            forms.forEach(form => {
                if (initializedSourceForms.has(form)) return;
                initializedSourceForms.add(form);
                let rules = {};
                try { rules = JSON.parse(form.dataset.sourceFieldRules || '{}'); } catch (_) { rules = {}; }
                const platformsMap = rules.platforms || {};
                const defaultRule = rules.default || {};
                const initialPlatform = form.dataset.initialPlatform || '';
                const initialSourceType = form.dataset.initialSourceType || '';
                const platformField = form.querySelector('[data-source-field="platform"]');
                const typeField = form.querySelector('[data-source-field="source_type"]');
                const platformInput = platformField?.querySelector('[data-popover-value]');
                if (!platformInput) return;
                const typeInput = typeField?.querySelector('[data-popover-value]');
                const externalLabel = form.querySelector('label[for="source-external-id"]');
                const syncIdentifier = () => {
                    if (externalLabel) externalLabel.textContent = rules.id_labels?.[typeInput?.value] || 'Внешний ID';
                };
                const syncAll = () => {
                    const platformKey = platformInput.value || '';
                    const rule = platformsMap[platformKey] || defaultRule;
                    const preserveType = platformKey === initialPlatform ? initialSourceType : '';
                    syncPopoverAllowed(typeField, rule.source_types, preserveType);
                    syncIdentifier();
                };
                typeInput?.addEventListener('change', syncIdentifier);
                platformInput.addEventListener('change', syncAll);
                syncAll();
            });
        };
        const pauseDialog = document.getElementById('search-pauses-dialog');
        pauseDialog?.querySelector('[data-search-copy]').addEventListener('click', async () => {
            const text = pauseDialog.querySelector('[data-search-request]').textContent;
            const status = pauseDialog.querySelector('[data-search-copy-result]');
            try {
                await navigator.clipboard.writeText(text);
                status.textContent = 'Скопировано. Отправьте обращение в поддержку.';
            } catch {
                status.textContent = 'Выделите и скопируйте текст обращения вручную.';
            }
        });
        initPopovers();
        initSourceSettingsForms();
        document.addEventListener('shell:popover-mount', event => {
            initPopovers(event.target);
            initSourceSettingsForms(event.target);
        });
        document.addEventListener('click', event => {
            document.querySelectorAll('[data-shell-popover]').forEach(popover => {
                if (!popover.contains(event.target)) closePopover(popover);
            });
        });
        const repositionConnectorMenus = event => {
            document.querySelectorAll('[data-connector-menu]').forEach(menu => {
                const panel = menu.querySelector('.shell-popover-panel');
                if (!panel.hidden && !(event.target instanceof Node && panel.contains(event.target))) {
                    menu.dispatchEvent(new Event('connector-menu:position'));
                }
            });
        };
        window.addEventListener('resize', repositionConnectorMenus);
        document.addEventListener('scroll', repositionConnectorMenus, true);
        // Registered shell dialogs are the only ones the shell manages.
        const shellDialogs = Array.from(document.querySelectorAll('dialog.shell-dialog, dialog.shell-drawer, dialog.shell-right-panel'));
        // Exact inline overflow saved by the first managed opening; the last
        // managed close writes it back verbatim (including an empty value).
        let scrollDepth = 0, savedOverflow;
        document.querySelectorAll('[data-dialog-open]').forEach(trigger => {
            trigger.setAttribute('aria-controls', trigger.dataset.dialogOpen);
            trigger.setAttribute('aria-expanded', 'false');
        });
        // Single focusable-controls source for the Tab trap and focus fallbacks.
        // Hidden inputs, hidden/inert subtrees and negative tabindex are excluded.
        const tabbables = root => Array.from(root.querySelectorAll(
            'a[href], button, input:not([type="hidden"]), select, textarea, [tabindex]'
        )).filter(el => !el.disabled && !el.hasAttribute('inert') && el.tabIndex >= 0 && usable(el));
        const restoreFocus = (root, launcher) => {
            if (launcher?.isConnected && usable(launcher)) launcher.focus();
            else if (root && usable(root)) root.focus();
            else document.getElementById('page-content')?.focus();
        };
        const claim = dialog => {
            if (!shellDialogs.includes(dialog) || !dialog.open || dialog.shellDepth) return;
            dialog.shellDepth = true;
            if (!scrollDepth) savedOverflow = document.body.style.overflow;
            scrollDepth++;
            document.body.style.overflow = 'hidden';
            document.querySelectorAll('[data-dialog-open]').forEach(trigger => {
                if (trigger.dataset.dialogOpen === dialog.id) {
                    // A single utility dialog serves distinct Settings tiles. Opening
                    // one connection does not expand all its sibling launchers.
                    const tile = trigger.closest('[data-connectors] [data-connector-platform]');
                    trigger.setAttribute('aria-expanded', String(!tile || trigger === dialog.shellLauncher));
                }
            });
        };
        const release = dialog => {
            if (dialog.shellDepth && scrollDepth) {
                scrollDepth--;
                if (!scrollDepth) document.body.style.overflow = savedOverflow;
            }
            dialog.shellDepth = false;
        };
        // Pages and modules (chat dock) announce their successful showModal via
        // this explicit event; the shell stays the only owner of scroll depth,
        // launcher hand-off and aria-expanded, and native close does the undo.
        // `bubbles` lets a dialog-local dispatch reach the document listener.
        const notifyOpened = dialog => dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', { detail: { dialog }, bubbles: true, composed: true }));
        document.addEventListener('app:shell-dialog-open', event => {
            const dialog = event.detail?.dialog || event.target;
            if (dialog instanceof HTMLDialogElement) claim(dialog);
        });
        const finishClose = dialog => {
            if (dialog.open || !dialog.shellDepth) return;
            release(dialog);
            delete dialog.dataset.shellClosing;
            dialog.shellCloseTicket = null;
            document.querySelectorAll('[data-dialog-open]').forEach(trigger => {
                if (trigger.dataset.dialogOpen === dialog.id) trigger.setAttribute('aria-expanded', 'false');
            });
            if (!dialog.shellHandingOff) restoreFocus(dialog, dialog.shellReturnFocus || dialog.shellLauncher);
            dialog.shellHandingOff = false;
            dialog.shellReturnFocus = null;
        };
        // The open attribute is authoritative even if a reused native dialog's
        // queued close event has not arrived. Both paths perform cleanup once.
        const dialogObserver = new MutationObserver(records => {
            records.forEach(record => finishClose(record.target));
        });
        // Keep the drawer modal (including its focus trap and scroll lock) until
        // the exit animation settles. Immediate native closes still serve handoffs.
        const requestDialogClose = dialog => {
            if (!dialog?.open) return;
            if (!dialog.classList.contains('shell-drawer') ||
                window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
                dialog.close();
                return;
            }
            if (dialog.shellCloseTicket) return;
            const ticket = dialog.shellCloseTicket = {};
            dialog.dataset.shellClosing = '';
            const motion = dialog.getAnimations?.().find(animation => animation.animationName === 'shell-drawer-out');
            const finish = () => {
                if (dialog.open && dialog.shellCloseTicket === ticket) dialog.close();
            };
            if (motion) motion.finished.then(finish, finish);
            else finish();
        };
        window.addEventListener('resize', () => {
            const drawer = document.getElementById('navigation-drawer');
            if (drawer?.open && !drawer.shellLauncher?.getClientRects().length) drawer.close();
        });
        shellDialogs.forEach(dialog => {
            dialogObserver.observe(dialog, { attributes: true, attributeFilter: ['open'] });
            dialog.addEventListener('cancel', event => {
                if (event.defaultPrevented) return;
                // Use the same explicit close path for Escape and close buttons.
                event.preventDefault();
                requestDialogClose(dialog);
            });
            dialog.addEventListener('close', () => finishClose(dialog));
            dialog.addEventListener('keydown', event => {
                if (event.key !== 'Tab') return;
                const controls = tabbables(dialog);
                if (!controls.length) { event.preventDefault(); dialog.focus(); return; }
                const first = controls[0], last = controls[controls.length - 1];
                if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) { event.preventDefault(); last.focus(); }
                else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog)) { event.preventDefault(); first.focus(); }
            });
            dialog.addEventListener('click', event => {
                const rect = dialog.getBoundingClientRect();
                if (event.target === dialog && (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom)) requestDialogClose(dialog);
            });
        });
        function openDialog(dialog, launcher = document.activeElement) {
            if (!dialog || dialog.open) return;
            const previous = launcher?.closest('dialog[open][data-dialog-handoff]');
            dialog.shellLauncher = launcher || document.activeElement;
            dialog.shellReturnFocus = previous?.shellReturnFocus || previous?.shellLauncher;
            if (previous && previous !== dialog) {
                previous.shellHandingOff = true;
                previous.close();
            }
            dialog.showModal();
            notifyOpened(dialog);
        }
        async function openInvites(launcher) {
            const dialog = document.getElementById('invite-dialog');
            if (!dialog) return;
            document.querySelectorAll('[data-shell-popover]').forEach(p => closePopover(p));
            // Leave the mobile drawer before giving the invitation dialog focus.
            const drawer = document.getElementById('navigation-drawer');
            const focusTarget = drawer?.open ? drawer.shellLauncher :
                (launcher?.closest('[data-shell-popover]')?.querySelector('[data-popover-trigger]') || launcher);
            if (drawer?.open) drawer.close();
            openDialog(dialog, focusTarget);
            const body = document.getElementById('invite-body');
            // Recheck current server capability on each opening; do not retain a
            // previously authorized invite list after role changes in another tab.
            if (body.dataset.loading === 'true') return;
            body.dataset.loading = 'true';
            body.innerHTML = '<div class="ui-skeleton-stack" role="status" aria-live="polite">'
                + '<span class="sr-only">Загрузка приглашений…</span>'
                + '<div class="ui-skeleton-row" aria-hidden="true"><span class="ui-skeleton-circle"></span>'
                + '<div class="ui-skeleton-stack" style="gap:.4rem;padding:0">'
                + '<span class="ui-skeleton-line ui-skeleton-line--title"></span>'
                + '<span class="ui-skeleton-line ui-skeleton-line--mid"></span></div></div>'
                + '<div class="ui-skeleton-row" aria-hidden="true"><span class="ui-skeleton-circle"></span>'
                + '<div class="ui-skeleton-stack" style="gap:.4rem;padding:0">'
                + '<span class="ui-skeleton-line ui-skeleton-line--title"></span>'
                + '<span class="ui-skeleton-line ui-skeleton-line--mid"></span></div></div></div>';
            try {
                const response = await fetch('/web/settings/invites', { headers: { Accept: 'text/html' }, cache: 'no-store' });
                if (!response.ok || response.redirected) throw new Error('load');
                body.innerHTML = await response.text();
                initPopovers(body);
            } catch (_) {
                body.textContent = 'Не удалось загрузить приглашения. Права могли измениться. ';
                const retry = document.createElement('button');
                retry.type = 'button'; retry.textContent = 'Повторить';
                retry.addEventListener('click', () => openInvites(launcher)); body.append(retry);
            } finally { body.dataset.loading = 'false'; }
        }
        document.addEventListener('click', event => {
            const close = event.target.closest('[data-dialog-close]');
            if (close) requestDialogClose(close.closest('dialog'));
            const toggle = event.target.closest('[data-dialog-open]');
            if (toggle) openDialog(document.getElementById(toggle.dataset.dialogOpen), toggle);
            const invite = event.target.closest('[data-invite-open]');
            if (invite) openInvites(invite);
        });
        if (document.querySelector('[data-invite-dialog][data-auto-open]')) openInvites(document.querySelector('[data-invite-open]'));
    });
})();

/* One authorized, context-bound snapshot drives both the bell and its rows. */
// User-owned display preferences, never authorization or durable acknowledgement.
const AttentionPreferences = {
    defaults() { return { version: 1, connections: true, tasks: true, popup: false, quiet: false, start: '22:00', end: '08:00' }; },
    key(userId) { return Number.isSafeInteger(userId) && userId > 0 ? 'app:attention:display:v1:user:' + userId : null; },
    categories: {
        results: 'Задачи и результаты', errors: 'Ошибки', connections: 'Подключения',
        reminders: 'Напоминания', approvals: 'Согласования', digests: 'Дайджесты и сводки',
        delivery: 'Проблемы доставки', limits: 'Лимиты и тариф'
    },
    valid(value) {
        if (!value || ![1, 2].includes(value.version) || Object.keys(value).length !== 7) return false;
        if (value.version === 1 && typeof value.connections !== 'boolean') return false;
        if (value.version === 2) {
            const modes = value.categories;
            if (!modes || Object.keys(modes).length !== Object.keys(this.categories).length ||
                !Object.keys(this.categories).every(key => ['off', 'center', 'popup'].includes(modes[key]))) return false;
        }
        for (const key of ['tasks', 'popup', 'quiet']) if (typeof value[key] !== 'boolean') return false;
        for (const key of ['start', 'end']) if (typeof value[key] !== 'string' || !/^([01]\d|2[0-3]):[0-5]\d$/.test(value[key])) return false;
        return !value.quiet || value.start !== value.end;
    },
    upgrade(value) {
        if (value.version === 2) return { ...value, categories: { ...value.categories } };
        const { connections, ...rest } = value;
        return { ...rest, version: 2, categories: {
            results: 'center', errors: 'popup', connections: connections ? 'popup' : 'off',
            reminders: 'popup', approvals: 'popup', digests: 'center',
            delivery: value.tasks ? 'popup' : 'off', limits: 'popup'
        } };
    },
    category(item) {
        if (item.kind === 'connection') return 'connections';
        if (item.kind === 'delivery' || item.kind === 'task') return 'delivery';
        return Object.hasOwn(this.categories, item.category) ? item.category : 'results';
    },
    mode(item, preferences) {
        return (preferences.categories || this.upgrade(preferences).categories)[this.category(item)];
    },
    readLocal(userId) {
        return this.readStoredLocal(userId) || this.defaults();
    },
    readStoredLocal(userId) {
        try {
            const key = this.key(userId), raw = key ? localStorage.getItem(key) : null;
            if (!raw) return null;
            const value = JSON.parse(raw);
            return this.valid(value) ? value : null;
        }
        catch (_) { return null; }
    },
    visible(item, preferences) {
        return this.mode(item, preferences) !== 'off';
    },
    quietNow(preferences, now = new Date()) {
        if (!preferences.quiet) return false;
        const minutes = time => Number(time.slice(0, 2)) * 60 + Number(time.slice(3));
        const current = now.getHours() * 60 + now.getMinutes(), start = minutes(preferences.start), end = minutes(preferences.end);
        return start < end ? current >= start && current < end : current >= start || current < end;
    }
};

function notificationPreferences(userId, csrf) {
    return {
        value: AttentionPreferences.defaults(), serverValue: null, message: '', loading: true, saving: false, requestId: 0,
        categories: AttentionPreferences.categories, hasLocal: !!AttentionPreferences.readStoredLocal(userId),
        init() {
            this.load();
            const sync = event => {
                if (event.detail.userId !== userId || this.loading || this.saving ||
                    JSON.stringify(this.serverValue) !== JSON.stringify(this.value)) return;
                this.setValue(event.detail.value);
            };
            window.addEventListener('app:attention-sync', sync);
            window.addEventListener('pagehide', () => {
                window.removeEventListener('app:attention-sync', sync);
                this.requestId++;
            }, { once: true });
        },
        setValue(value) {
            this.value = AttentionPreferences.upgrade(value);
            this.serverValue = AttentionPreferences.upgrade(value);
        },
        validValue(value) {
            return !!AttentionPreferences.key(userId) && AttentionPreferences.valid(value);
        },
        mode(key) { return this.value.categories?.[key] || 'off'; },
        toggle(key, popup, checked) {
            this.value.categories[key] = popup ? (checked ? 'popup' : 'center') : (checked ? 'center' : 'off');
        },
        async post(path, value) {
            const body = { _csrf: csrf };
            if (value) body.preferences = value;
            const response = await fetch('/web/notifications/preferences' + path, {
                method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-App-User': String(userId) },
                body: JSON.stringify(body), cache: 'no-store'
            });
            if (!response.ok || response.redirected) throw new Error('save');
            const data = await response.json();
            if (data.user_id !== userId || !this.validValue(data.preferences)) throw new Error('identity');
            return data.preferences;
        },
        async load(force = true) {
            if (!force && (this.loading || this.saving)) return;
            if (!AttentionPreferences.key(userId)) { this.loading = false; this.message = 'Не удалось подтвердить пользователя.'; return; }
            const requestId = ++this.requestId;
            this.loading = true;
            try {
                const response = await fetch('/web/notifications/preferences', {
                    headers: { Accept: 'application/json', 'X-App-User': String(userId) }, cache: 'no-store'
                });
                if (!response.ok || response.redirected) throw new Error('load');
                const data = await response.json();
                if (requestId !== this.requestId) return;
                if (data.user_id !== userId || !this.validValue(data.preferences)) throw new Error('identity');
                if (!force && this.serverValue !== null && JSON.stringify(this.serverValue) !== JSON.stringify(this.value)) return;
                this.setValue(data.preferences);
                this.message = '';
                window.dispatchEvent(new CustomEvent('app:attention-preferences', { detail: { userId, value: this.value } }));
            } catch (_) {
                if (requestId === this.requestId) {
                    if (this.serverValue === null) this.serverValue = { ...this.value };
                    this.message = 'Не удалось загрузить настройки. Повторите попытку.';
                }
            }
            finally { if (requestId === this.requestId) this.loading = false; }
        },
        async save() {
            if (this.loading || this.saving) return;
            if (!AttentionPreferences.key(userId)) { this.message = 'Не удалось подтвердить пользователя.'; return; }
            if (!this.validValue(this.value)) { this.message = 'Проверьте значения настроек и времени.'; return; }
            const requestId = ++this.requestId;
            this.saving = true; this.message = '';
            try {
                const value = await this.post('', this.value);
                if (requestId !== this.requestId) return;
                this.setValue(value);
                window.dispatchEvent(new CustomEvent('app:attention-preferences', { detail: { userId, value } }));
                this.message = 'Настройки сохранены для вашего аккаунта.';
            } catch (_) { if (requestId === this.requestId) this.message = 'Не удалось сохранить настройки.'; }
            finally { if (requestId === this.requestId) this.saving = false; }
        },
        async restore() {
            if (this.loading || this.saving) return;
            const requestId = ++this.requestId;
            this.saving = true; this.message = '';
            try {
                const value = await this.post('/reset', null);
                if (requestId !== this.requestId) return;
                this.setValue(value);
                window.dispatchEvent(new CustomEvent('app:attention-preferences', { detail: { userId, value } }));
                this.message = 'Настройки восстановлены.';
            } catch (_) { if (requestId === this.requestId) this.message = 'Не удалось восстановить настройки.'; }
            finally { if (requestId === this.requestId) this.saving = false; }
        },
        async importLocal() {
            if (this.loading || this.saving) return;
            const local = AttentionPreferences.readStoredLocal(userId);
            if (!local) { this.message = 'В этом браузере нет сохранённых настроек для импорта.'; return; }
            this.value = AttentionPreferences.upgrade(local);
            await this.save();
        }
    };
}

function renderSearchPauses(notices, headers, csrf) {
    const dialog = document.getElementById?.('search-pauses-dialog');
    if (!dialog) return;
    const renew = [], support = [], limited = new Map();
    const providers = new Map([['vk', 'VK'], ['telegram', 'Telegram'], ['max', 'MAX']]);
    for (const item of Array.isArray(notices) ? notices : []) {
        if (!Number.isSafeInteger(item?.task_id) || item.task_id <= 0) continue;
        const name = providers.get(item.provider) || 'соцсети';
        if (item.limit === true) {
            const run = Number.isSafeInteger(item.run_id) && item.run_id > 0 ? item.run_id : null;
            limited.set(item.task_id, {name, run, item, progress: typeof item.progress === "string" ? item.progress : ""});
            continue;
        }
        const list = item.provider === 'vk' && item.reconnect === true ? renew : support;
        list.push('№' + item.task_id + ' (' + name + ')');
    }
    const visible = renew.length || support.length || limited.size;
    const batches = [...limited.values()].some(item => item.progress);
    const volume = [...limited.values()].some(item => !item.progress);
    const heading = batches ? 'Поиск приостановлен' : 'Поиск по расписанию приостановлен';
    for (const title of document.querySelectorAll('#search-pauses-title, .search-pause-banner[data-search-pauses] strong')) {
        title.textContent = heading;
    }
    for (const launcher of document.querySelectorAll('button[data-search-pauses]')) launcher.title = heading;
    dialog.querySelector('[data-search-limit]').hidden = !limited.size;
    for (const message of dialog.querySelectorAll('[data-search-limit] > p')) message.hidden = !volume;
    for (const container of document.querySelectorAll('[data-search-limit-links]')) {
        // Keep focus on unchanged links during the shell's periodic refresh.
        for (const link of [...container.children]) {
            if (!limited.has(Number(link.dataset.taskId))) link.remove();
        }
        for (const [id, {name, run, item, progress}] of limited) {
            let group = container.querySelector('[data-task-id="' + id + '"]');
            if (!group) {
                group = document.createElement('div');
                group.className = 'ui-toolbar';
                group.dataset.taskId = id;
                container.append(group);
            }
            let link = group.querySelector('a');
            if (!link) {
                link = document.createElement('a');
                link.className = 'ui-button';
                link.dataset.taskId = id;
                link.target = '_blank';
                link.rel = 'noopener';
                group.append(link);
            }
            link.href = '/web/tasks/' + id + (run ? '?tab=manage#run-' + run : progress ? '?tab=manage' : '?edit=1#task-queries');
            const title = typeof item.title === 'string' && item.title.trim() ? item.title : 'Задача №' + id;
            link.textContent = run ? title + ' · Запуск №' + run : 'Открыть задачу №' + id + ' (' + name + ')';
            let description = group.querySelector('p[data-progress-id="' + id + '"]');
            if (progress && !description) {
                description = document.createElement('p');
                description.dataset.taskId = id;
                description.dataset.progressId = id;
                group.append(description);
            }
            if (description) description.textContent = progress;
            const valid = run && csrf && headers && Number.isSafeInteger(item.revision) && item.revision > 0;
            for (const [command, label, allowed] of [
                ['continue', 'Продолжить', item.can_continue], ['skip', 'Пропустить остаток периода', item.can_skip],
            ]) {
                let form = group.querySelector('form[data-action="' + command + '"]');
                if (form && (!valid || allowed !== true || form.elements.parent.value !== String(run))) {
                    form.remove();
                    form = null;
                }
                if (!valid || allowed !== true || form) continue;
                form = document.createElement('form');
                form.dataset.taskId = id;
                form.dataset.action = command;
                form.method = 'post';
                form.action = '/web/tasks/' + id + '/search-batch';
                if (command === 'skip') {
                    form.dataset.confirmTitle = 'Пропустить остаток периода?';
                    form.dataset.confirmLabel = 'Пропустить остаток';
                    form.dataset.confirm = 'Вернуться к оставшимся публикациям этого периода будет невозможно. Собранные записи останутся. Следующий запуск по расписанию начнётся с конца этого периода.';
                }
                const fields = {_csrf: csrf, workspace: headers['X-App-Workspace'], actor: headers['X-App-User'],
                    revision: item.revision, parent: run, command};
                for (const [key, value] of Object.entries(fields)) {
                    const input = document.createElement('input');
                    input.type = 'hidden';
                    input.name = key;
                    input.value = value;
                    form.append(input);
                }
                const submit = document.createElement('button');
                submit.type = 'submit';
                submit.className = 'ui-button';
                submit.textContent = label;
                form.append(submit);
                group.append(form);
            }
        }
    }
    if (!visible && dialog.open) dialog.close();
    for (const el of document.querySelectorAll('[data-search-pauses]')) el.hidden = !visible;
    for (const el of document.querySelectorAll('[data-search-support]')) el.hidden = !support.length;
    for (const el of document.querySelectorAll('[data-search-renew]')) {
        el.hidden = !renew.length;
        el.searchContext = renew.length ? headers : null;
    }
    const explanation = document.querySelector('[data-search-explanation]');
    if (explanation) explanation.textContent = [
        batches ? 'Откройте задачу, чтобы проверить результаты и доступные действия.' : '',
        volume ? 'Достигнут лимит объёма поиска. Уточните поисковые фразы в задаче.' : '',
        renew.length ? 'Для поиска в VK нужен повторный вход.' : '',
        support.length ? 'Не удалось выполнить запрос. Обратитесь в поддержку.' : '',
    ].filter(Boolean).join(' ');
    dialog.querySelector('[data-search-tasks]').textContent = renew.length ? 'Задачи ' + renew.join(', ') : '';
    const request = dialog.querySelector('[data-search-request]');
    const text = support.length ? 'Помогите восстановить поиск по расписанию. Задачи ' + support.join(', ') + '.' : '';
    if (text !== request.textContent) {
        request.textContent = text;
        dialog.querySelector('[data-search-copy-result]').textContent = '';
    }
}

// Only server-authorized live interruptions. Never carry a file name or path in a notification.
function browserFolderNotices(pauses, workspaceId, userId) {
    const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;
    const notices = new Map();
    for (const row of Array.isArray(pauses) ? pauses : []) {
        if (!row || !uuid.test(row.folder_id) ||
            !(row.task_id === null || (Number.isSafeInteger(row.task_id) && row.task_id > 0)) ||
            !Number.isSafeInteger(row.processed) || row.processed < 0) continue;
        const key = 'folder:' + (uuid.test(row.incident_id) ? row.incident_id : row.folder_id);
        notices.set(key, {
            key, kind: 'browser_folder', task_id: row.task_id, workspace_id: workspaceId, user_id: userId,
            category: 'connections', action: 'open', read_id: null, created_at: '',
            title: 'Поиск на локальном диске приостановлен' + (row.task_id ? ' · Задача №' + row.task_id : ''),
            message: 'Обработано файлов: ' + row.processed + '. Продолжите в том же браузере на исходном устройстве.',
            folder_id: row.folder_id
        });
    }
    return [...notices.values()];
}

function renderBrowserPauses(notices) {
    document.querySelectorAll('[data-browser-pauses]').forEach(panel => {
        const task = Number(panel.dataset.browserPauses);
        const selected = notices.filter(n => !task || n.task_id === task);
        const signature = JSON.stringify(selected.map(n => [n.key, n.message, n.folder_id, n.task_id]));
        if (panel.dataset.state === signature) return;
        panel.dataset.state = signature;
        panel.hidden = !selected.length;
        panel.replaceChildren();
        for (const item of selected) {
            const section = document.createElement('section');
            section.className = 'ui-callout ui-callout--warning search-pause-banner';
            const body = document.createElement('div');
            const title = document.createElement('strong');
            title.textContent = item.title;
            const message = document.createElement('p');
            message.textContent = item.message;
            body.append(title, message);
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'ui-button ui-button-soft';
            button.dataset.browserFolder = item.folder_id;
            if (item.task_id) button.dataset.browserTask = item.task_id;
            button.textContent = 'Открыть папку';
            section.append(body, button);
            panel.append(section);
        }
    });
}

// Embedded task cards have no bell of their own. Only read status while visible.
document.addEventListener('DOMContentLoaded', () => {
    const panel = document.querySelector('[data-browser-embedded]');
    if (!panel) return;
    const user = Number(panel.dataset.userId), tenant = Number(panel.dataset.tenantId);
    let active = true, loading = false;
    const refresh = async () => {
        if (!active || document.hidden || loading) return;
        loading = true;
        try {
            const response = await fetch('/web/browser-folders/status', {cache: 'no-store', redirect: 'error'});
            const data = response.ok && await response.json();
            if (!active) return;
            const paused = data.user_id === user && data.tenant_id === tenant && Array.isArray(data.items)
                ? data.items.filter(row => row.state === 'paused') : [];
            renderBrowserPauses(browserFolderNotices(paused, tenant, user));
        } catch (_) { renderBrowserPauses([]); }
        finally { loading = false; }
    };
    const timer = setInterval(refresh, 30000);
    const stop = () => {
        active = false;
        clearInterval(timer);
        document.removeEventListener('visibilitychange', refresh);
        window.removeEventListener('app:browser-folder-changed', refresh);
        renderBrowserPauses([]);
    };
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('app:browser-folder-changed', refresh);
    window.addEventListener('app:context-changed', stop, {once: true});
    window.addEventListener('pagehide', stop, {once: true});
    refresh();
});

function notificationsBell(csrf, workspaceId, userId, toastMs) {
    const toastTimers = new Map();
    const toastEnabled = Number.isInteger(toastMs) && toastMs >= 1000 && toastMs <= 30000;
    return {
        openModal: false, loading: false, items: [], error: '', pending: false,
        hasMore: false, complete: false, contextChanged: false, generation: 0,
        preferences: AttentionPreferences.defaults(), preferencesReady: false,
        filter: 'all', expanded: new Set(), popupText: '', popupVisible: false, popupKeys: new Set(), primed: false,
        preferenceRequestId: 0,
        taskToasts: [], hasSearchRenewal: false, folderNotices: [],
        init() {
            document.getElementById('source-connect-dialog')?.addEventListener('close', () => {
                if (this.openModal || document.querySelector('[data-search-pauses]:not([hidden])')) this.load();
                if (this.openModal) this.$refs.dialog?.focus();
            });
            const preferencesChanged = event => {
                if (event.detail?.userId !== userId || !AttentionPreferences.valid(event.detail.value)) return;
                this.preferenceRequestId++;
                this.preferences = AttentionPreferences.upgrade(event.detail.value);
                this.preferencesReady = true;
                this.popupVisible = false;
                this.clearTaskToasts();
            };
            window.addEventListener('app:attention-preferences', preferencesChanged);
            const refresh = async () => {
                if (!document.hidden) { await this.loadPreferences(); await this.load(); }
            };
            if (document.querySelector('[data-notification-editor]')) this.load();
            else refresh();
            const poll = window.setInterval(refresh, 30000);
            const folderChanged = () => this.load();
            window.addEventListener('app:browser-folder-changed', folderChanged);
            const foreground = refresh;
            document.addEventListener('visibilitychange', foreground);
            const changed = () => this.reset('Контекст изменился. Перезагрузите страницу.');
            window.addEventListener('app:context-changed', changed);
            window.addEventListener('pagehide', () => {
                window.clearInterval(poll);
                window.removeEventListener('app:context-changed', changed);
                window.removeEventListener('app:attention-preferences', preferencesChanged);
                window.removeEventListener('app:browser-folder-changed', folderChanged);
                document.removeEventListener('visibilitychange', foreground);
                this.generation++;
                this.preferenceRequestId++;
                this.contextChanged = true;
                renderSearchPauses([]); this.setFolderNotices([]);
                this.items = [];
                this.clearTaskToasts();
            }, { once: true });
        },
        headers() { return { Accept: 'application/json', 'X-App-Workspace': String(workspaceId), 'X-App-User': String(userId) }; },
        async loadPreferences() {
            if (this.contextChanged) return;
            const requestId = ++this.preferenceRequestId;
            try {
                const response = await fetch('/web/notifications/preferences', {
                    headers: { Accept: 'application/json', 'X-App-User': String(userId) }, cache: 'no-store'
                });
                if (requestId !== this.preferenceRequestId) return;
                if (!response.ok || response.redirected) throw new Error('preferences');
                const data = await response.json();
                if (requestId !== this.preferenceRequestId || this.contextChanged || data.user_id !== userId) return;
                if (!AttentionPreferences.valid(data.preferences)) throw new Error('shape');
                this.preferencesReady = true;
                window.dispatchEvent(new CustomEvent('app:attention-sync', { detail: { userId, value: data.preferences } }));
                const changed = JSON.stringify(this.preferences) !== JSON.stringify(data.preferences);
                this.preferences = data.preferences;
                if (changed) { this.popupVisible = false; this.clearTaskToasts(); }
            } catch (_) {
                if (requestId === this.preferenceRequestId) { this.preferencesReady = false; this.popupVisible = false; this.clearTaskToasts(); }
            }
        },
        matches(data) { return data?.context?.workspace_id === workspaceId && data?.context?.user_id === userId; },
        reset(message) {
            renderSearchPauses([]); this.setFolderNotices([]);
            this.generation++; this.preferenceRequestId++; this.items = []; this.hasMore = false; this.complete = false;
            this.loading = false; this.pending = false; this.contextChanged = true; this.error = message;
            this.popupVisible = false; this.popupKeys.clear(); this.clearTaskToasts();
            if (this.openModal) this.$nextTick(() => this.$refs.dialog?.focus());
        },
        validItem(item) {
            if (!item || typeof item.key !== 'string' || !item.key || item.scope !== 'personal' ||
                typeof item.title !== 'string' || typeof item.message !== 'string' || typeof item.created_at !== 'string') return false;
            if (item.kind === 'notification') return item.user_id === userId &&
                Number.isSafeInteger(item.workspace_id) && item.workspace_id > 0 &&
                Number.isSafeInteger(item.id) && item.id > 0 && item.read_id === item.id && item.action === 'read' &&
                item.key === `notification:user:${userId}:${item.id}` && item.destination === `/notifications/open/${item.id}`;
            if (item.kind === 'delivery') return item.user_id === userId &&
                Number.isSafeInteger(item.workspace_id) && item.workspace_id > 0 && item.read_id === null && item.action === 'open' &&
                item.key.startsWith(`delivery:${item.workspace_id}:${userId}:`) &&
                item.destination === `/notifications/delivery/${item.workspace_id}`;
            return item.kind === 'connection' && item.workspace_id === workspaceId && item.read_id === null &&
                item.action === 'open' && item.destination === '/settings?tab=connections';
        },
        reconcile(data) {
            const unavailable = data.unavailable ?? [];
            if (!Array.isArray(unavailable) || unavailable.some(source => !['connections', 'deliveries', 'messages'].includes(source)) ||
                data.complete !== (unavailable.length === 0)) throw new Error('sources');
            const kinds = { connections: 'connection', deliveries: 'delivery', messages: 'notification' };
            const failedKinds = new Set(unavailable.map(source => kinds[source]));
            // Keep failed categories visible as stale, never actionable. A successful
            // refresh drops revoked receipts; no workspace task signals are synthesized.
            const retained = this.items.filter(item => failedKinds.has(item.kind))
                .map(item => ({ ...item, read_id: null, action: 'none' }));
            const merged = new Map([...retained, ...data.notifications].map(item => [item.key, item]));
            const rank = { connection: 0, delivery: 1, notification: 2 };
            const items = [...merged.values()].sort((a, b) => rank[a.kind] - rank[b.kind] ||
                b.created_at.localeCompare(a.created_at) || b.key.localeCompare(a.key));
            this.hasMore = data.has_more || items.length > 100 || (retained.length > 0 && this.hasMore);
            this.items = items.slice(0, 100); this.complete = data.complete;
        },
        setFolderNotices(rows) {
            this.folderNotices = browserFolderNotices(rows, workspaceId, userId);
            renderBrowserPauses(this.folderNotices);
        },
        visibleItems() { return [...this.folderNotices, ...this.items].filter(item => AttentionPreferences.visible(item, this.preferences)); },
        filtered() { return Object.values(AttentionPreferences.upgrade(this.preferences).categories).includes('off'); },
        needsAction(n) { return n.kind !== 'notification' || n.severity === 'action_required' ||
            ['reminders', 'approvals', 'connections', 'errors'].includes(n.category); },
        categoryLabel(n) { return AttentionPreferences.categories[AttentionPreferences.category(n)]; },
        timeLabel(n) {
            const date = new Date(n.created_at);
            return Number.isNaN(date.getTime()) ? '' :
                date.toLocaleString('ru-RU', { dateStyle: 'medium', timeStyle: 'short' });
        },
        group(n) {
            return n.group_key && this.needsAction(n) && n.read_id ?
                JSON.stringify([n.workspace_id, n.group_key, n.title, n.message]) : n.key;
        },
        rows() {
            const groups = new Map(), rows = [];
            for (const n of this.visibleItems()) {
                if (this.filter === 'action' && !this.needsAction(n)) continue;
                if (this.filter === 'unread' && !n.read_id) continue;
                const group = this.group(n), first = groups.get(group);
                if (first) {
                    first.repeats++;
                    if (!this.expanded.has(group)) continue;
                }
                const row = { ...n, group, repeats: 0 };
                if (!first) groups.set(group, row);
                rows.push(row);
            }
            return rows;
        },
        showPopup() { return this.popupVisible && this.preferencesReady && !this.openModal && !this.error &&
            this.preferences.popup && !AttentionPreferences.quietNow(this.preferences) && this.visibleItems().length > 0; },
        badge() { const count = this.visibleItems().length; return this.error ? (count ? count + ' · ?' : '?') : String(count) + (this.hasMore && !this.filtered() ? '+' : ''); },
        toastLabel(status) {
            if (status === 'success') return 'Успех';
            if (status === 'error') return 'Ошибка';
            if (status === 'warning') return 'Предупреждение';
            return '';
        },
        dismissTaskToast(key) {
            clearTimeout(toastTimers.get(key));
            toastTimers.delete(key);
            this.taskToasts = this.taskToasts.filter(item => item.key !== key);
        },
        clearTaskToasts() {
            for (const timer of toastTimers.values()) clearTimeout(timer);
            toastTimers.clear();
            this.taskToasts = [];
        },
        isTaskToast(item) {
            return toastEnabled && item.kind === 'notification' && this.validItem(item) &&
                (item.toast_status === 'cancelled' || !!this.toastLabel(item.toast_status));
        },
        showTaskToast(item) {
            if (toastTimers.has(item.key)) return;
            if (this.taskToasts.length >= 3) this.dismissTaskToast(this.taskToasts[0].key);
            this.taskToasts.push({ key: item.key, title: item.title, status: item.toast_status });
            toastTimers.set(item.key, setTimeout(() => this.dismissTaskToast(item.key), toastMs));
        },
        considerPopup() {
            // Do not re-announce an older item that simply moved into the bounded window after a read.
            const groups = new Set([...this.folderNotices, ...this.items].map(n => this.group(n)));
            // Run receipts have distinct immutable inbox IDs even when their bell rows aggregate.
            const fresh = this.visibleItems().filter(n => (this.isTaskToast(n) || !this.popupKeys.has(this.group(n))) &&
                (!n.id || n.id > (this.lastId || 0)) && AttentionPreferences.mode(n, this.preferences) === 'popup');
            this.lastId = Math.max(this.lastId || 0, ...this.items.map(n => n.id || 0));
            if (!this.complete || AttentionPreferences.quietNow(this.preferences)) this.clearTaskToasts();
            const allowed = this.primed && this.preferencesReady && this.complete && !this.openModal &&
                this.preferences.popup && !AttentionPreferences.quietNow(this.preferences);
            const ordinary = fresh.filter(item => !this.isTaskToast(item));
            if (allowed) {
                // IDs are scoped server receipt IDs, not display sort or string-key order.
                const outcomes = fresh.filter(item => this.isTaskToast(item) && item.toast_status !== 'cancelled');
                outcomes.sort((a, b) => a.id - b.id).slice(-3).forEach(item => this.showTaskToast(item));
            }
            this.popupVisible = allowed && ordinary.length > 0;
            if (this.popupVisible) {
                const item = ordinary.find(n => this.needsAction(n)) || ordinary[0];
                const labels = { errors: 'Проверьте ошибку выполнения', connections: 'Проверьте доступ к сервису',
                    delivery: 'Проверьте доставку дайджеста', reminders: 'Наступило время напоминания',
                    approvals: 'Нужно ваше решение', limits: 'Проверьте лимиты тарифа',
                    results: 'Есть новый результат', digests: 'Готова новая сводка' };
                this.popupText = item.kind === 'browser_folder' ? item.title : labels[AttentionPreferences.category(item)];
            }
            if (this.complete) {
                this.popupKeys = groups;
                this.primed = true;
                for (const group of this.expanded) if (!groups.has(group)) this.expanded.delete(group);
            }
        },
        open() {
            if (this.openModal) return;
            this.filter = 'all';
            this.expanded.clear();
            this.clearTaskToasts();
            this.popupVisible = false; this.openModal = true; this.savedOverflow = document.body.style.overflow;
            document.body.style.overflow = 'hidden';
            this.$nextTick(() => { this.$refs.dialog.showModal(); this.$refs.dialog.focus(); });
            this.load();
        },
        close() {
            if (!this.openModal) return;
            this.$refs.dialog?.close(); this.openModal = false;
            document.body.style.overflow = this.savedOverflow || '';
            this.$nextTick(() => {
                this.$refs.bell?.focus();
            });
        },
        trapFocus(event) {
            const controls = Array.from(this.$refs.dialog.querySelectorAll('button, a[href], input, select, textarea, [tabindex="0"]')).filter(el => el.getClientRects().length && !el.disabled);
            const first = controls[0], last = controls[controls.length - 1];
            if (!first) { event.preventDefault(); this.$refs.dialog.focus(); return; }
            if (event.shiftKey && (document.activeElement === first || document.activeElement === this.$refs.dialog)) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && (document.activeElement === last || document.activeElement === this.$refs.dialog)) { event.preventDefault(); first.focus(); }
        },
        async readOne(item) {
            if (this.pending || this.loading || this.contextChanged || !this.validItem(item) || !item.read_id || !this.items.some(n => n.key === item.key && n.read_id === item.read_id)) return;
            const generation = this.generation;
            this.pending = true; this.error = '';
            let read = false;
            try {
                const response = await fetch('/web/notifications/read/' + item.read_id, {
                    method: 'POST', headers: { ...this.headers(), 'Content-Type': 'application/x-www-form-urlencoded' },
                    body: new URLSearchParams({ _csrf: csrf, workspace_id: String(workspaceId) })
                });
                if (generation !== this.generation) return;
                if ([401, 403, 409].includes(response.status) || response.redirected) {
                    this.reset('Доступ или контекст изменился. Перезагрузите страницу.'); return;
                }
                if (!response.ok) throw new Error('read');
                const data = await response.json();
                if (generation !== this.generation) return;
                if (!this.matches(data) || !data.ok) {
                    this.reset('Не удалось подтвердить доступ к сообщению. Перезагрузите страницу.'); return;
                }
                // Read acknowledges only this User receipt, never a shared event/problem.
                this.items = this.items.filter(n => n.kind !== 'notification' || n.key !== item.key);
                for (const n of this.items) if (n.key === item.key) n.read_id = null;
                read = true;
                this.$nextTick(() => this.$refs.dialog?.focus());
            } catch (_) { if (generation === this.generation) this.error = 'Не удалось отметить сообщение прочитанным.'; }
            finally { if (generation === this.generation) this.pending = false; }
            if (read) await this.load();
            if (this.openModal) this.$nextTick(() => this.$refs.dialog?.focus());
        },
        linkLabel(item) {
            if (item.workspace_id !== workspaceId && item.kind === 'notification') return 'Открыть в другом пространстве';
            if (item.category === 'connections') return 'Проверить доступ';
            if (item.kind === 'delivery') return 'Открыть доставку';
            return 'Открыть';
        },
        hasUnread() { return this.rows().some(n => n.read_id); },
        async readAll() {
            if (this.pending || this.loading || this.contextChanged || !this.hasUnread()) return;
            const generation = this.generation;
            this.pending = true; this.error = '';
            let read = false;
            try {
                const body = new URLSearchParams({ _csrf: csrf, workspace_id: String(workspaceId) });
                for (const n of this.rows()) if (n.read_id) body.append('ids', String(n.read_id));
                const response = await fetch('/web/notifications/read-all', {
                    method: 'POST', headers: { ...this.headers(), 'Content-Type': 'application/x-www-form-urlencoded' },
                    body
                });
                if (generation !== this.generation) return;
                if ([401, 403, 409].includes(response.status) || response.redirected) {
                    this.reset('Доступ или контекст изменился. Перезагрузите страницу.'); return;
                }
                if (!response.ok) throw new Error('read-all');
                const data = await response.json();
                if (generation !== this.generation) return;
                if (!data || !this.matches(data) || !Number.isInteger(data.marked)) {
                    this.reset('Не удалось подтвердить доступ к сообщениям. Перезагрузите страницу.'); return;
                }
                read = true;
                this.$nextTick(() => this.$refs.dialog?.focus());
            } catch (_) { if (generation === this.generation) this.error = 'Не удалось отметить все сообщения прочитанными.'; }
            finally { if (generation === this.generation) this.pending = false; }
            if (read) await this.load();
            if (this.openModal) this.$nextTick(() => this.$refs.dialog?.focus());
        },
        async load() {
            if (this.loading || this.pending || this.contextChanged) return;
            const generation = this.generation;
            this.loading = true;
            try {
                const response = await fetch('/web/notifications', { headers: this.headers(), cache: 'no-store' });
                if (generation !== this.generation) return;
                if ([401, 403, 409].includes(response.status) || response.redirected) {
                    this.reset('Доступ или контекст изменился. Перезагрузите страницу.'); return;
                }
                if (!response.ok) throw new Error('load');
                const data = await response.json();
                if (generation !== this.generation) return;
                if (!this.matches(data)) { this.reset('Контекст изменился. Перезагрузите страницу.'); return; }
                if (!Array.isArray(data.notifications) || data.notifications.length > 100 ||
                    data.count !== data.notifications.length || typeof data.complete !== 'boolean' || typeof data.has_more !== 'boolean' ||
                    typeof data.task_events_authorized !== 'boolean' ||
                    !data.notifications.every(n => this.validItem(n)) || new Set(data.notifications.map(n => n.key)).size !== data.notifications.length) throw new Error('shape');
                this.reconcile(data);
                this.setFolderNotices(data.browser_pauses);
                this.hasSearchRenewal = Array.isArray(data.search_pauses) && data.search_pauses.some(n => n?.reconnect === true);
                renderSearchPauses(data.search_pauses, this.headers(), csrf);
                this.error = data.complete ? '' : 'Часть уведомлений недоступна. Состояние не полностью известно.';
                this.considerPopup();
            } catch (_) { if (generation === this.generation) { renderSearchPauses([]); this.setFolderNotices([]); this.complete = false; this.clearTaskToasts(); this.error = 'Не удалось обновить уведомления. Показаны ранее известные сообщения.'; } }
            finally { if (generation === this.generation) this.loading = false; }
        }
    };
}
