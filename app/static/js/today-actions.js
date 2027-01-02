/* Today dashboard interactive drawers: quick reply (with workspace/actor-scoped draft retention) and decision review. */
(() => {
  const memDrafts = new Map();
  let vkAttentionRequest;

  document.addEventListener('today:vk-verified', async ({detail}) => {
    const root = document.querySelector('[data-today-workspace]');
    const dialog = document.getElementById('source-connect-dialog');
    const attention = root?.querySelector('#today-attention');
    const row = [...(attention?.querySelectorAll('[data-today-personal-vk]') || [])]
      .find((node) => node.dataset.todayItem === detail?.itemKey);
    if (!row || !dialog || !root.dataset.workspaceId || !root.dataset.userId) return;

    vkAttentionRequest?.abort();
    const request = new AbortController();
    vkAttentionRequest = request;
    const locationKey = () => window.location.pathname + window.location.search;
    const url = locationKey();
    try {
      // Re-read the canonical, authenticated Today view for this exact scope.
      // A generic connected VK card is not evidence about other bindings.
      const response = await fetch(url, {
        credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error',
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(15000)]),
      });
      if (!response.ok) return;
      const view = document.createElement('template');
      view.innerHTML = await response.text();
      const fresh = view.content.querySelector('[data-today-workspace]');
      if (fresh?.dataset.workspaceId !== root.dataset.workspaceId || fresh?.dataset.userId !== root.dataset.userId) {
        return;
      }
      const verified = fresh.querySelector('#today-attention[data-today-attention-complete]');
      // Personal warning keys include the state. A changed-but-still-stale
      // connection must retain its warning even if its previous key vanished.
      if (!verified || verified.querySelector('[data-today-personal-vk]')) return;

      const apply = () => {
        if (request.signal.aborted || vkAttentionRequest !== request || !root.isConnected ||
            !row.isConnected || locationKey() !== url) return;
        if (dialog.open) {
          dialog.addEventListener('close', () => queueMicrotask(apply), {once: true});
          return;
        }
        const list = row.parentElement;
        const remaining = list.children.length - 1;
        const freshEmpty = verified.querySelector('[data-today-section-empty="attention"]');
        if (!remaining && !freshEmpty) return;

        if (row.contains(document.activeElement)) {
          attention.focus({preventScroll: true});
        }

        row.remove();
        if (!remaining) {
          attention.replaceChildren(freshEmpty.cloneNode(true));
          attention.hidden = true;
          const sidebarEl = attention.closest('[data-today-sidebar]');
          const gridEl = sidebarEl?.closest('[data-today-workspace-grid]');
          const toggleEl = document.querySelector('[data-today-sidebar-toggle]');
          if (sidebarEl && !sidebarEl.querySelector(':scope > section:not([hidden])')) {
            sidebarEl.dataset.hasContent = '0';
            sidebarEl.hidden = true;
            gridEl?.classList.remove('has-open-sidebar');
            if (toggleEl) toggleEl.hidden = true;
          }
        } else {
          const count = attention.querySelector('.today-count');
          if (count) count.textContent = String(remaining);
        }
      };
      apply();
    } catch (_) {
      // Keep the existing warning when an authenticated, complete read fails.
    }
  });

  function draftStorageKey(threadId) {
    const root = document.querySelector('[data-today-workspace]');
    const ws = root?.dataset.workspaceId || '0';
    const uid = root?.dataset.userId || '0';
    return `today-reply-draft:${ws}:${uid}:${threadId}`;
  }

  function loadDraft(threadId) {
    const key = draftStorageKey(threadId);
    if (memDrafts.has(key)) return memDrafts.get(key) || '';
    try {
      return sessionStorage.getItem(key) || '';
    } catch (_) {
      return '';
    }
  }

  function saveDraft(threadId, value) {
    const key = draftStorageKey(threadId);
    memDrafts.set(key, value);
    try {
      if (value) sessionStorage.setItem(key, value);
      else sessionStorage.removeItem(key);
    } catch (_) {
      /* ignore storage quota/privacy mode errors */
    }
  }

  function wireDialogClose(dialog) {
    if (!dialog || dialog.dataset.wired) return;
    dialog.dataset.wired = '1';
    dialog.addEventListener('click', (event) => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      if (
        !rect.width ||
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      ) {
        dialog.close();
      }
    });
    dialog.addEventListener('close', () => {
      const launcher = dialog._todayLauncher;
      dialog._todayLauncher = null;
      if (launcher && launcher.isConnected && typeof launcher.focus === 'function') {
        launcher.focus();
      }
    });
    dialog.querySelectorAll('[data-today-dialog-close]').forEach((btn) => {
      btn.addEventListener('click', () => dialog.close());
    });
  }

  // Reuse the versioned canonical completion/reopen endpoints. Opening, Escape or Cancel
  // never submits or flips the checkbox. Only a confirmed success refreshes Today.
  document.addEventListener('click', (event) => {
    const completeTrigger = event.target.closest('[data-today-complete]');
    const reopenTrigger = completeTrigger ? null : event.target.closest('[data-today-reopen]');
    const trigger = completeTrigger || reopenTrigger;
    const dialog = document.getElementById('today-complete-dialog');
    if (!trigger || !dialog || dialog.open) return;
    const isReopen = Boolean(reopenTrigger);
    const taskId = isReopen ? trigger.dataset.todayReopen : trigger.dataset.todayComplete;
    if (!/^\d+$/.test(taskId)) return;
    if (trigger.matches('input[type="checkbox"]')) {
      event.preventDefault();
    }
    const form = dialog.querySelector('[data-today-complete-form]');
    const version = trigger.dataset.taskVersion;
    if (!form || !/^[1-9]\d*$/.test(version)) return;
    wireDialogClose(dialog);
    dialog._todayLauncher = trigger;
    dialog.shellLauncher = trigger;
    form.action = '/web/tasks/' + taskId + (isReopen ? '/reopen' : '/complete');
    form.dataset.mode = isReopen ? 'reopen' : 'complete';
    form.elements.expected_version.value = version;
    const submitBtn = form.querySelector('[type=submit]');
    submitBtn.disabled = false;
    submitBtn.textContent = 'Да, подтверждаю';
    form.querySelector('[role=status]').textContent = '';
    const titleEl = dialog.querySelector('#today-complete-title');
    if (titleEl) titleEl.textContent = isReopen ? 'Открыть задачу снова?' : 'Закрыть задачу?';
    const labelEl = dialog.querySelector('[data-today-complete-label]');
    if (labelEl) labelEl.textContent = trigger.dataset.taskLabel || '';
    const actionEl = dialog.querySelector('[data-today-complete-action]');
    if (actionEl) {
      actionEl.textContent = isReopen
        ? ' вернётся в список открытых дел.'
        : ' будет отмечена как выполненная.';
    }
    dialog.querySelector('[data-today-recurring-note]').hidden = isReopen || trigger.dataset.recurring !== '1';
    dialog.showModal();
    dialog.dispatchEvent(new CustomEvent('app:shell-dialog-open', { detail: { dialog }, bubbles: true }));
  });

  document.addEventListener('submit', async (event) => {
    const form = event.target.closest('[data-today-complete-form]');
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector('[type=submit]');
    if (button.disabled || !form.closest('dialog')?.open) return;
    button.disabled = true;
    const status = form.querySelector('[role=status]');
    const isReopen = form.dataset.mode === 'reopen';
    try {
      const response = await fetch(form.action, {
        method: 'POST', body: new FormData(form), credentials: 'same-origin', redirect: 'manual'
      });
      if (response.type === 'opaqueredirect' || response.status === 303) {
        window.location.reload();
        return;
      }
      if (response.status === 409) {
        status.textContent = isReopen
          ? 'Нельзя открыть задачу — возможно, день уже сменился или задача изменилась. Обновите страницу.'
          : 'Задача изменилась. Обновите страницу.';
      } else {
        status.textContent = isReopen
          ? 'Не удалось открыть задачу. Проверьте доступ и обновите страницу.'
          : 'Не удалось закрыть задачу. Проверьте доступ и обновите страницу.';
      }
    } catch (_) { status.textContent = 'Ответ не получен. Проверьте состояние задачи перед повтором.'; }
  });

  document.addEventListener('click', (event) => {
    const replyTrigger = event.target.closest('[data-today-reply-open]');
    if (replyTrigger) {
      const drawer = document.getElementById('today-reply-drawer');
      if (!drawer) return;
      wireDialogClose(drawer);
      const tid = replyTrigger.dataset.threadId || '';
      const inboundId = replyTrigger.dataset.inboundId || '';
      const sender = replyTrigger.dataset.sender || '';
      const channel = replyTrigger.dataset.channel || '';
      const subject = replyTrigger.dataset.subject || '';
      const inboundText = replyTrigger.dataset.inboundText || '';
      const threadHref = replyTrigger.dataset.threadHref || '/web/communications';
      const replyUrl = replyTrigger.dataset.replyUrl || '/web/communications/reply';

      drawer.querySelector('[data-reply-sender]').textContent = sender || subject;
      drawer.querySelector('[data-reply-meta]').textContent = [channel.toUpperCase(), subject].filter(Boolean).join(' · ');
      const bubble = drawer.querySelector('[data-reply-inbound]');
      if (bubble) {
        bubble.textContent = inboundText || 'Откройте диалог, чтобы просмотреть полную переписку.';
      }
      const form = drawer.querySelector('[data-today-reply-form]');
      const textarea = drawer.querySelector('#today-reply-text');
      const status = drawer.querySelector('[data-today-reply-status]');
      const submitBtn = form ? form.querySelector('button[type="submit"]') : null;
      const openLink = drawer.querySelector('[data-reply-thread-link]');
      if (openLink) openLink.href = threadHref;
      if (form) {
        form.action = replyUrl;
        form.dataset.threadId = tid;
        delete form.dataset.draftRequestKey;
        form.querySelector('input[name="thread_id"]').value = tid;
        form.querySelector('input[name="inbound_message_id"]').value = inboundId;
        form.querySelector('input[name="subject"]').value = subject;
      }
      if (textarea) textarea.value = loadDraft(tid) || replyTrigger.dataset.prefillDraft || "";
      if (status) status.replaceChildren();
      if (submitBtn) submitBtn.disabled = !inboundId;
      drawer.showModal();
      if (textarea) textarea.focus();
      return;
    }

    const decisionTrigger = event.target.closest('[data-today-decision-review]');
    if (decisionTrigger) {
      const dialog = document.getElementById('today-decision-dialog');
      if (!dialog) return;
      wireDialogClose(dialog);
      const title = decisionTrigger.dataset.title || 'Согласовать действие?';
      const origin = decisionTrigger.dataset.origin || 'Результат агента';
      const recipient = decisionTrigger.dataset.recipient || 'Не указан';
      const preview = decisionTrigger.dataset.preview || decisionTrigger.dataset.summary || '';
      const approveUrl = decisionTrigger.dataset.approveUrl || '';
      const rejectUrl = decisionTrigger.dataset.rejectUrl || '';
      const payloadHash = decisionTrigger.dataset.payloadHash || '';
      const hashField = decisionTrigger.dataset.hashField || 'payload_hash';
      const fallbackHref = decisionTrigger.dataset.href || '/web/commands';

      dialog.querySelector('[data-decision-origin]').textContent = origin;
      dialog.querySelector('[data-decision-title]').textContent = title;
      dialog.querySelector('[data-decision-recipient]').textContent = recipient;
      dialog.querySelector('[data-decision-preview]').textContent = preview;
      const draftInput = dialog.querySelector('[data-decision-draft-input]');
      const diffBox = dialog.querySelector('[data-decision-diff]');
      const diffOld = dialog.querySelector('[data-decision-diff-old]');
      const diffNew = dialog.querySelector('[data-decision-diff-new]');
      const editStatus = dialog.querySelector('[data-decision-edit-status]');
      const approveBtn = dialog.querySelector('[data-decision-approve-btn]');
      const itemKeyInput = dialog.querySelector('[data-decision-item-key-input]');
      const editedInput = dialog.querySelector('[data-decision-edited-input]');
      dialog.dataset.originalDraft = preview;
      dialog.dataset.itemKey = decisionTrigger.dataset.itemKey || '';
      if (draftInput) draftInput.value = preview;
      if (diffBox) diffBox.hidden = true;
      if (diffOld) diffOld.textContent = preview;
      if (diffNew) diffNew.textContent = preview;
      if (editStatus) editStatus.textContent = '';
      if (approveBtn) approveBtn.textContent = 'Согласовать';
      if (itemKeyInput) itemKeyInput.value = decisionTrigger.dataset.itemKey || '';
      if (editedInput) editedInput.value = '';

      const approveForm = dialog.querySelector('[data-decision-approve-form]');
      const rejectForm = dialog.querySelector('[data-decision-reject-form]');
      const fallbackLink = dialog.querySelector('[data-decision-fallback-link]');
      const canDirectApprove = Boolean(approveUrl && (hashField !== 'expected_payload_hash' || payloadHash));
      const canDirectReject = Boolean(rejectUrl && (hashField !== 'expected_payload_hash' || payloadHash));

      [
        [approveForm, approveUrl, canDirectApprove],
        [rejectForm, rejectUrl, canDirectReject],
      ].forEach(([formEl, actionUrl, enabled]) => {
        if (!formEl) return;
        formEl.hidden = !enabled;
        if (!enabled) return;
        formEl.action = actionUrl;
        const hashInput = formEl.querySelector('[data-decision-hash-input]');
        if (hashInput) {
          hashInput.name = hashField;
          hashInput.value = payloadHash;
          hashInput.disabled = !payloadHash;
        }
      });

      if (fallbackLink) {
        fallbackLink.href = fallbackHref;
        fallbackLink.hidden = canDirectApprove;
      }
      dialog.showModal();
    }
  });

  document.addEventListener('input', (event) => {
    const textarea = event.target.closest('#today-reply-text');
    if (!textarea) return;
    const form = textarea.closest('[data-today-reply-form]');
    if (form && form.dataset.threadId) {
      saveDraft(form.dataset.threadId, textarea.value);
    }
  });

  document.addEventListener('submit', async (event) => {
    const form = event.target.closest('[data-today-reply-form]');
    if (!form) return;
    event.preventDefault();
    const tid = form.dataset.threadId || '';
    const textarea = form.querySelector('#today-reply-text');
    const status = form.querySelector('[data-today-reply-status]');
    const button = form.querySelector('button[type="submit"]');
    if (!textarea || !status || !button || button.disabled) return;

    const text = textarea.value.trim();
    if (!text) return;
    saveDraft(tid, textarea.value);
    button.disabled = true;
    status.replaceChildren();
    status.textContent = 'Создаём черновик ответа…';

    try {
      if (!form.dataset.draftRequestKey) form.dataset.draftRequestKey = crypto.randomUUID();
      const data = new FormData(form);
      data.set('idempotency_key', form.dataset.draftRequestKey);
      const response = await fetch(form.action, {
        method: 'POST',
        body: data,
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      if (response.status === 201) {
        saveDraft(tid, '');
        status.textContent = 'Черновик ответа создан и передан на согласование. ';
        const link = document.createElement('a');
        link.href = '/web/communications?tab=outbox';
        link.textContent = 'Открыть исходящие →';
        link.className = 'underline';
        status.append(link);
        return;
      }
      if (response.status === 401 || response.status === 403) {
        status.textContent = 'Черновик сохранён. Требуется повторная авторизация или проверка доступа.';
      } else if (response.status === 404) {
        status.textContent = 'Черновик сохранён: исходное сообщение или контакт недоступны.';
      } else {
        status.textContent = 'Черновик сохранён: не удалось отправить ответ. Повторите попытку.';
      }
    } catch (_) {
      status.textContent = 'Черновик сохранён: ошибка сети при отправке.';
    }
    button.disabled = false;
  });

  // Docked right sidebar for Replies & Decisions (mirrors /web/tasks/{id} docked panel).
  const grid = document.querySelector('[data-today-workspace-grid]');
  const sidebar = grid?.querySelector('[data-today-sidebar]');
  const headerToggle = document.querySelector('[data-today-sidebar-toggle]');
  const closeBtn = sidebar?.querySelector('[data-today-sidebar-close]');
  if (grid && sidebar && sidebar.dataset.hasContent === '1') {
    const wsId = grid.dataset.workspaceId || '0';
    const storageKey = 'today_inbox_sidebar_' + wsId;
    const wide = window.matchMedia('(min-width: 64rem)');
    let desktopOpen = true;
    try {
      desktopOpen = localStorage.getItem(storageKey) !== 'closed';
    } catch (_) { /* optional display preference */ }

    function applySidebar(open, userAction = false) {
      const visible = wide.matches ? open : true;
      grid.classList.toggle('has-open-sidebar', wide.matches && open);
      sidebar.hidden = !visible;
      if (headerToggle) {
        headerToggle.setAttribute('aria-expanded', String(wide.matches && open));
        headerToggle.setAttribute('aria-label', open ? 'Свернуть боковую панель' : 'Открыть боковую панель');
      }
      if (userAction && wide.matches) {
        desktopOpen = open;
        try { localStorage.setItem(storageKey, open ? 'open' : 'closed'); } catch (_) { /* optional */ }
        if (!open && headerToggle) headerToggle.focus();
      }
    }

    applySidebar(desktopOpen, false);
    headerToggle?.addEventListener('click', () => applySidebar(!desktopOpen, true));
    closeBtn?.addEventListener('click', () => applySidebar(false, true));
    wide.addEventListener('change', () => applySidebar(desktopOpen, false));

    document.addEventListener('click', (event) => {
      const jump = event.target.closest('[data-today-sidebar-jump]');
      if (!jump || !wide.matches || desktopOpen) return;
      applySidebar(true, true);
    });
  }

  // P23-T53: Inline HITL draft diff preview & audit recording on Today decision dialog
  document.addEventListener('input', (event) => {
    const draftInput = event.target.closest('[data-decision-draft-input]');
    if (!draftInput) return;
    const dialog = draftInput.closest('#today-decision-dialog');
    if (!dialog) return;
    const original = (dialog.dataset.originalDraft || '').trim();
    const current = draftInput.value.trim();
    const changed = Boolean(current && current !== original);
    const diffBox = dialog.querySelector('[data-decision-diff]');
    const diffOld = dialog.querySelector('[data-decision-diff-old]');
    const diffNew = dialog.querySelector('[data-decision-diff-new]');
    const approveBtn = dialog.querySelector('[data-decision-approve-btn]');
    const editedInput = dialog.querySelector('[data-decision-edited-input]');
    if (diffBox) diffBox.hidden = !changed;
    if (diffOld) diffOld.textContent = original;
    if (diffNew) diffNew.textContent = current;
    if (approveBtn) approveBtn.textContent = changed ? 'Одобрить с правками' : 'Согласовать';
    if (editedInput) editedInput.value = changed ? current : '';
  });

  document.addEventListener('submit', async (event) => {
    const approveForm = event.target.closest('[data-decision-approve-form]');
    if (!approveForm || approveForm.dataset.auditDone === '1') return;
    const dialog = approveForm.closest('#today-decision-dialog');
    const draftInput = dialog?.querySelector('[data-decision-draft-input]');
    if (!dialog || !draftInput) return;
    const original = (dialog.dataset.originalDraft || '').trim();
    const edited = draftInput.value.trim();
    if (!edited || edited === original) return;
    event.preventDefault();
    const statusEl = dialog.querySelector('[data-decision-edit-status]');
    const csrf = approveForm.querySelector('input[name="_csrf"]')?.value || '';
    try {
      const fd = new FormData();
      fd.set('_csrf', csrf);
      fd.set('item_key', dialog.dataset.itemKey || '');
      fd.set('original_draft', original);
      fd.set('edited_draft', edited);
      const res = await fetch('/web/today/brief-draft-audit', {
        method: 'POST',
        body: fd,
        credentials: 'same-origin',
        headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      });
      if (!res.ok) {
        if (statusEl) statusEl.textContent = 'Не удалось сохранить правки в аудит. Проверьте текст.';
        return;
      }
      if (statusEl) statusEl.textContent = 'Правки записаны в аудит, отправляем подтверждение…';
      approveForm.dataset.auditDone = '1';
      approveForm.submit();
    } catch (_) {
      if (statusEl) statusEl.textContent = 'Ошибка сети при сохранении правок в аудит.';
    }
  });

  // P23-T53: Workspace & Personal Memory tabs + AJAX toggle/edit
  const memoryPanel = document.querySelector('[data-today-memory-panel]');
  if (memoryPanel) {
    memoryPanel.addEventListener('click', (event) => {
      const tab = event.target.closest('[data-memory-tab]');
      if (tab) {
        const target = tab.dataset.memoryTab;
        memoryPanel.querySelectorAll('[data-memory-tab]').forEach((btn) => {
          const active = btn.dataset.memoryTab === target;
          btn.classList.toggle('is-active', active);
          btn.setAttribute('aria-selected', String(active));
        });
        memoryPanel.querySelectorAll('[data-memory-pane]').forEach((pane) => {
          pane.hidden = pane.dataset.memoryPane !== target;
        });
        return;
      }
      const editOpen = event.target.closest('[data-memory-edit-open]');
      if (editOpen) {
        const row = editOpen.closest('[data-memory-rule-id]');
        const form = row?.querySelector('[data-memory-edit-form]');
        if (form) {
          form.hidden = !form.hidden;
          if (!form.hidden) form.querySelector('input[name="rule_text"]')?.focus();
        }
        return;
      }
      const editCancel = event.target.closest('[data-memory-edit-cancel]');
      if (editCancel) {
        const form = editCancel.closest('[data-memory-edit-form]');
        if (form) form.hidden = true;
      }
    });

    memoryPanel.addEventListener('change', async (event) => {
      const toggle = event.target.closest('[data-memory-active-toggle]');
      if (!toggle) return;
      const form = toggle.closest('[data-memory-toggle-form]');
      const row = toggle.closest('[data-memory-rule-id]');
      if (!form || !row) return;
      toggle.disabled = true;
      try {
        const fd = new FormData(form);
        fd.set('is_active', toggle.checked ? '1' : '0');
        const res = await fetch(form.action, {
          method: 'POST',
          body: fd,
          credentials: 'same-origin',
          headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        });
        if (!res.ok) {
          toggle.checked = !toggle.checked;
        } else {
          row.classList.toggle('is-inactive', !toggle.checked);
        }
      } catch (_) {
        toggle.checked = !toggle.checked;
      } finally {
        toggle.disabled = false;
      }
    });

    memoryPanel.addEventListener('submit', async (event) => {
      const editForm = event.target.closest('[data-memory-edit-form]');
      if (!editForm) return;
      event.preventDefault();
      const row = editForm.closest('[data-memory-rule-id]');
      const btn = editForm.querySelector('[type="submit"]');
      if (btn) btn.disabled = true;
      try {
        const res = await fetch(editForm.action, {
          method: 'POST',
          body: new FormData(editForm),
          credentials: 'same-origin',
          headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        });
        if (res.ok) {
          const data = await res.json();
          const textEl = row?.querySelector('[data-memory-rule-text]');
          if (textEl && data?.rule?.rule_text) textEl.textContent = data.rule.rule_text;
          editForm.hidden = true;
        }
      } finally {
        if (btn) btn.disabled = false;
      }
    });
  }
})();
