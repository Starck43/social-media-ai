(() => {
    // Delegated: partial results may be replaced after the modal opens.
    const copyFeedbackTimers = new WeakMap();
    document.addEventListener("click", async event => {
        const button = event.target.closest("[data-answer-copy]");
        if (!button) return;
        const tools = button.closest(".task-answer-tools");
        const text = tools.querySelector("[data-answer-text]").content.textContent;
        const feedback = tools.querySelector("[data-answer-feedback]");
        try {
            await navigator.clipboard.writeText(text);
            feedback.textContent = "Ответ скопирован";
        } catch {
            feedback.textContent = "Буфер обмена недоступен. Выделите текст ответа и скопируйте вручную.";
        }
        const prevTimer = copyFeedbackTimers.get(feedback);
        if (prevTimer) clearTimeout(prevTimer);
        copyFeedbackTimers.set(feedback, window.setTimeout(() => {
            feedback.textContent = "";
            copyFeedbackTimers.delete(feedback);
        }, 3000));
    });
    // P23-T52: Clickable inline source citations & Source Inspector inside digests/results.
    function safeAnswerCitationUrl(url) {
        if (typeof url !== "string") return "";
        const raw = url.trim();
        if (!raw || raw.length > 2048 || /[\s\\\x00-\x1f\x7f]/.test(raw)) return "";
        if (raw.startsWith("/web/") && !raw.startsWith("//")) return raw;
        if (/^https?:\/\//i.test(raw)) return raw;
        return "";
    }

    function boundaryLabel(boundary) {
        if (boundary === "local_only") return "Локальный контур";
        if (boundary === "company") return "Корпоративный контур";
        return "Облачный контур";
    }

    const activeAnswerRefs = new WeakMap();

    document.addEventListener("click", event => {
        const closeBtn = event.target.closest("[data-answer-inspector-close]");
        if (closeBtn) {
            const container = closeBtn.closest("[data-task-answer]");
            const inspector = container?.querySelector("[data-answer-source-inspector]");
            if (inspector) inspector.hidden = true;
            container?.querySelectorAll("[data-citation-pin]").forEach(el => el.setAttribute("aria-pressed", "false"));
            return;
        }
        const askBtn = event.target.closest("[data-answer-inspector-ask]");
        if (askBtn) {
            const container = askBtn.closest("[data-task-answer]");
            const ref = container ? activeAnswerRefs.get(container) : null;
            if (!ref || ref.revoked) return;
            const title = ref.title || ("источник [" + ref.index + "]");
            window.dispatchEvent(new CustomEvent("app:ask-agent-fact", {
                detail: {
                    sourceRef: ref,
                    prompt: `Проверь подробнее факт из источника [${ref.index}] («${title}»): какие детали, даты и ограничения там есть?`,
                },
            }));
            return;
        }
        const pin = event.target.closest("[data-task-answer] [data-citation-pin]");
        if (!pin) return;
        const container = pin.closest("[data-task-answer]");
        const dataScript = container?.querySelector("[data-answer-source-refs]");
        const inspector = container?.querySelector("[data-answer-source-inspector]");
        if (!dataScript || !inspector) return;
        let refs = [];
        try { refs = JSON.parse(dataScript.textContent || "[]"); } catch { refs = []; }
        const idx = Number(pin.getAttribute("data-citation-index"));
        const ref = Array.isArray(refs) ? refs.find(r => Number(r?.index) === idx) : null;
        if (!ref) return;
        activeAnswerRefs.set(container, ref);
        container.querySelectorAll("[data-citation-pin]").forEach(el => {
            el.setAttribute("aria-pressed", Number(el.getAttribute("data-citation-index")) === idx ? "true" : "false");
        });
        const idxEl = inspector.querySelector("[data-answer-inspector-index]");
        const typeEl = inspector.querySelector("[data-answer-inspector-type]");
        const boundaryEl = inspector.querySelector("[data-answer-inspector-boundary]");
        const titleEl = inspector.querySelector("[data-answer-inspector-title]");
        const metaEl = inspector.querySelector("[data-answer-inspector-meta]");
        const excerptEl = inspector.querySelector("[data-answer-inspector-excerpt]");
        const openLink = inspector.querySelector("[data-answer-inspector-open]");
        const askEl = inspector.querySelector("[data-answer-inspector-ask]");
        if (idxEl) idxEl.textContent = "[" + ref.index + "]";
        if (typeEl) typeEl.textContent = ref.source_type || "Источник";
        if (boundaryEl) boundaryEl.textContent = boundaryLabel(ref.boundary || "cloud");
        if (titleEl) titleEl.textContent = ref.title || ("Источник #" + ref.index);
        if (metaEl) {
            const parts = [ref.author, ref.timestamp].filter(Boolean);
            metaEl.textContent = parts.join(" · ");
            metaEl.hidden = !parts.length;
        }
        if (excerptEl) {
            excerptEl.textContent = ref.excerpt || "";
            excerptEl.hidden = !ref.excerpt;
        }
        if (openLink) {
            const href = !ref.revoked ? safeAnswerCitationUrl(ref.open_url) : "";
            openLink.setAttribute("href", href || "#");
            openLink.hidden = !href;
        }
        if (askEl) askEl.hidden = Boolean(ref.revoked);
        inspector.hidden = false;
    });

    const modal = document.querySelector("[data-task-results-modal]");
    const modalBody = modal ? modal.querySelector("[data-task-results-modal-body]") : null;
    const modalTitle = modal ? modal.querySelector("[data-task-results-modal-title]") : null;
    const modalEditLink = modal ? modal.querySelector("[data-results-modal-edit]") : null;
    const modalCardLink = modal ? modal.querySelector("[data-results-modal-card]") : null;
    const modalCloseBtn = modal ? modal.querySelector("[data-results-modal-close]") : null;

    const lightbox = document.querySelector("[data-results-lightbox]");
    const lightboxImg = lightbox ? lightbox.querySelector("[data-lightbox-img]") : null;
    const lightboxCounter = lightbox ? lightbox.querySelector("[data-lightbox-counter]") : null;
    const lightboxExtLink = lightbox ? lightbox.querySelector("[data-lightbox-ext]") : null;
    const lightboxCloseBtn = lightbox ? lightbox.querySelector("[data-lightbox-close]") : null;
    const lightboxPrevBtn = lightbox ? lightbox.querySelector("[data-lightbox-prev]") : null;
    const lightboxNextBtn = lightbox ? lightbox.querySelector("[data-lightbox-next]") : null;
    const lightboxViewport = lightbox ? lightbox.querySelector("[data-lightbox-viewport]") : null;
    const lightboxLoading = lightbox ? lightbox.querySelector("[data-lightbox-loading]") : null;
    const lightboxVideoSlot = lightbox ? lightbox.querySelector("[data-lightbox-video-slot]") : null;
    const lightboxThumbs = lightbox ? lightbox.querySelector("[data-lightbox-thumbs]") : null;

    let opener = null;
    let activeController = null;
    let galleryItems = [];
    let galleryIndex = 0;
    let lightboxOpener = null;
    let slideToken = 0;
    let videoResolveController = null;
    let swipeStart = null;
    const vkPlayerCache = new Map();
    const pagerObservers = new WeakMap();

    function loadingMarkup() {
        const wrap = document.createElement("div");
        wrap.className = "ui-skeleton-stack";
        wrap.setAttribute("role", "status");
        wrap.setAttribute("aria-live", "polite");
        const label = document.createElement("span");
        label.className = "sr-only";
        label.textContent = "Загружаем выводы и публикации…";
        wrap.append(label);
        for (let i = 0; i < 2; i += 1) {
            const card = document.createElement("div");
            card.className = "ui-skeleton-card";
            card.setAttribute("aria-hidden", "true");
            const t = document.createElement("span");
            t.className = "ui-skeleton-line ui-skeleton-line--title";
            const l1 = document.createElement("span");
            l1.className = "ui-skeleton-line";
            const l2 = document.createElement("span");
            l2.className = "ui-skeleton-line ui-skeleton-line--mid";
            card.append(t, l1, l2);
            wrap.append(card);
        }
        return wrap;
    }

    function resultsFallbackUrl(resultsUrl, selectedRunId) {
        try {
            const fallback = new URL(resultsUrl, window.location.origin);
            fallback.searchParams.delete("partial");
            if (selectedRunId !== undefined && selectedRunId !== null && String(selectedRunId) !== "") {
                fallback.searchParams.set("run_id", String(selectedRunId));
            }
            return fallback.pathname + fallback.search + fallback.hash;
        } catch (_) {
            return resultsUrl;
        }
    }

    function renderResultsError(container, message, fallbackHref) {
        if (!container) return;
        const box = document.createElement("div");
        box.className = "task-results-error";
        box.setAttribute("role", "alert");
        const text = document.createElement("p");
        text.textContent = message;
        box.append(text);
        if (fallbackHref) {
            const link = document.createElement("a");
            link.className = "ui-control";
            link.href = fallbackHref;
            link.textContent = "Открыть страницу результатов";
            box.append(link);
        }
        container.replaceChildren(box);
    }

    function clearAckNotice(scope) {
        if (!scope) return;
        const host = scope.closest?.("[data-task-results-modal]") || scope.parentElement || document;
        host?.querySelectorAll?.("[data-results-ack-error]").forEach((node) => node.remove());
    }

    function showAckError(scope, message) {
        if (!scope) return;
        const modalHost = scope.closest?.("[data-task-results-modal]");
        const host = modalHost || scope.parentElement || scope;
        clearAckNotice(scope);
        const alert = document.createElement("p");
        alert.className = "task-results-ack-error";
        alert.setAttribute("role", "alert");
        alert.setAttribute("data-results-ack-error", "");
        alert.textContent = message;
        if (modalHost && modalBody && modalBody.parentElement === host) {
            host.insertBefore(alert, modalBody);
        } else if (host && typeof host.insertBefore === "function") {
            host.insertBefore(alert, scope);
        } else {
            scope.append(alert);
        }
    }

    function refreshFreshResultCounts() {
        document.querySelectorAll("[data-fresh-workspace-group]").forEach((group) => {
            const count = group.querySelectorAll("[data-fresh-run]").length;
            if (count === 0) {
                group.remove();
                return;
            }
            const badge = group.querySelector(".today-results-ws-head .today-count");
            if (badge) badge.textContent = String(count);
        });
        const total = document.querySelectorAll("[data-fresh-run]").length;
        const totalBadge = document.querySelector(".today-fresh-results .today-results-title-wrap .today-count");
        if (total === 0) {
            if (totalBadge) totalBadge.remove();
            const feed = document.querySelector(".today-fresh-results");
            const groups = feed?.querySelector(".today-results-groups");
            if (groups) {
                const done = document.createElement("div");
                done.className = "today-empty-inline";
                done.setAttribute("data-fresh-visible-done", "");
                done.setAttribute("role", "status");
                const text = document.createElement("span");
                text.textContent =
                    "Видимые новые результаты просмотрены. Обновите ленту, чтобы проверить остальные непросмотренные.";
                const link = document.createElement("a");
                link.className = "today-section-link";
                link.href = window.location.pathname + window.location.search;
                link.setAttribute("data-fresh-refresh", "");
                link.textContent = "Обновить ленту →";
                done.append(text, link);
                groups.replaceWith(done);
            }
        } else if (totalBadge) {
            totalBadge.textContent = String(total);
        }
    }

    function markFreshRunSeen(runId) {
        if (runId === undefined || runId === null || String(runId) === "") return;
        document.querySelectorAll("[data-fresh-run]").forEach((row) => {
            if (row.getAttribute("data-fresh-run") === String(runId)) {
                row.remove();
            }
        });
        refreshFreshResultCounts();
    }

    async function acknowledgeRun({ url, csrf, taskId, runId, scope, signal, onSuccess }) {
        if (!url || !csrf || !taskId) return false;
        const body = new URLSearchParams();
        body.set("_csrf", csrf);
        body.set("task_id", String(taskId));
        if (runId !== undefined && runId !== null && String(runId) !== "") body.set("run_id", String(runId));
        try {
            const response = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                signal,
                headers: {
                    "X-Requested-With": "XMLHttpRequest",
                    Accept: "application/json",
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                },
                body,
            });
            const payload = await response.json().catch(() => null);
            if (signal?.aborted) return false;
            if (!response.ok || !payload || payload.ok !== true) {
                let message = "Не удалось отметить результат просмотренным. Попробуйте ещё раз.";
                if (response.status === 403 || response.status === 404) {
                    message = "Доступ к результату изменился. Результат не отмечен просмотренным.";
                } else if (response.status === 503 || payload?.error === "storage_unavailable") {
                    message = "Хранилище временно недоступно. Результат не отмечен просмотренным.";
                }
                showAckError(scope, message);
                return false;
            }
            clearAckNotice(scope);
            if (typeof onSuccess === "function") onSuccess();
            return true;
        } catch (err) {
            if (err && err.name === "AbortError") return false;
            showAckError(scope, "Не удалось отметить результат просмотренным. Проверьте соединение и попробуйте ещё раз.");
            return false;
        }
    }

    function disconnectPagers(container) {
        if (!container) return;
        const set = pagerObservers.get(container);
        if (set) {
            set.forEach((observer) => observer.disconnect());
            set.clear();
        }
        if (typeof container.querySelectorAll === "function") {
            container.querySelectorAll("[data-posts-pager]").forEach((pager) => {
                if (pager._postsObserver) {
                    pager._postsObserver.disconnect();
                    pager._postsObserver = null;
                }
            });
        }
    }

    async function loadNextPostsPage(pager) {
        if (!pager || !pager.isConnected) return;
        const nextUrl = pager.dataset.postsNextUrl;
        if (!nextUrl || pager.dataset.postsLoading === "1") return;
        const wrap = pager.closest("[data-posts-wrap]");
        const list = wrap ? wrap.querySelector("[data-posts-list]") : null;
        if (!list) return;

        const moreBtn = pager.querySelector("[data-posts-more]");
        const statusEl = pager.querySelector("[data-posts-status]");
        pager.dataset.postsLoading = "1";
        if (moreBtn) moreBtn.disabled = true;
        if (statusEl) {
            statusEl.textContent = "Загружаем публикации…";
            statusEl.hidden = false;
        }

        try {
            const response = await fetch(nextUrl, {
                headers: { Accept: "text/html" },
                credentials: "same-origin",
            });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            const html = await response.text();
            if (!pager.isConnected || !list.isConnected) return;

            const tpl = document.createElement("template");
            tpl.innerHTML = html;
            const sentinel = tpl.content.querySelector("[data-posts-next-sentinel]");
            const nextPageUrl = sentinel ? sentinel.getAttribute("data-posts-next-url") || "" : "";
            const nextRemaining = sentinel ? sentinel.getAttribute("data-posts-remaining") || "" : "";
            if (sentinel) sentinel.remove();

            list.append(tpl.content);
            pager.dataset.postsLoading = "";

            if (nextPageUrl) {
                pager.dataset.postsNextUrl = nextPageUrl;
                pager.dataset.postsRemaining = nextRemaining;
                const remainingNum = Number.parseInt(nextRemaining, 10);
                if (moreBtn) {
                    moreBtn.disabled = false;
                    moreBtn.textContent =
                        Number.isFinite(remainingNum) && remainingNum > 0
                            ? `Показать ещё (${remainingNum})`
                            : "Показать ещё";
                }
                if (statusEl) {
                    statusEl.textContent = "";
                    statusEl.hidden = true;
                }
                if (pager._postsObserver) {
                    const target = pager.querySelector("[data-posts-sentinel]") || pager;
                    pager._postsObserver.unobserve(target);
                    pager._postsObserver.observe(target);
                }
            } else {
                if (pager._postsObserver) {
                    pager._postsObserver.disconnect();
                    pager._postsObserver = null;
                }
                pager.remove();
            }
        } catch (_) {
            if (!pager.isConnected) return;
            pager.dataset.postsLoading = "";
            if (moreBtn) {
                moreBtn.disabled = false;
                moreBtn.textContent = "Повторить";
            }
            if (statusEl) {
                statusEl.textContent = "Не удалось загрузить публикации.";
                statusEl.hidden = false;
            }
        }
    }

    function initPostsPagers(container) {
        if (!container || typeof container.querySelectorAll !== "function") return;
        disconnectPagers(container);
        if (typeof IntersectionObserver !== "function") return;

        const scrollRoot =
            container.matches?.("[data-task-results-modal-body]")
                ? container
                : container.closest?.("[data-task-results-modal-body]") || null;

        let observerSet = pagerObservers.get(container);
        if (!observerSet) {
            observerSet = new Set();
            pagerObservers.set(container, observerSet);
        }

        container.querySelectorAll("[data-posts-pager]").forEach((pager) => {
            if (pager._postsObserver) return;
            const target = pager.querySelector("[data-posts-sentinel]") || pager;
            const observer = new IntersectionObserver(
                (entries) => {
                    if (entries.some((entry) => entry.isIntersecting)) {
                        loadNextPostsPage(pager);
                    }
                },
                { root: scrollRoot, rootMargin: "220px 0px", threshold: 0 }
            );
            pager._postsObserver = observer;
            observerSet.add(observer);
            observer.observe(target);
        });
    }

    async function loadResultsPartial(container, resultsUrl, { signal, onLoaded, selectedRunId,
        verifyTask = "", onHttpError } = {}) {
        if (!container || !resultsUrl) return false;
        disconnectPagers(container);
        container.replaceChildren(loadingMarkup());
        const targetUrl = new URL(resultsUrl, window.location.origin);
        targetUrl.searchParams.set("partial", "1");
        if (selectedRunId !== undefined && selectedRunId !== null && String(selectedRunId) !== "") {
            targetUrl.searchParams.set("run_id", String(selectedRunId));
        }

        try {
            const response = await fetch(targetUrl.href, {
                headers: { Accept: "text/html" },
                signal,
                redirect: verifyTask ? "error" : "follow",
                cache: verifyTask ? "no-store" : "default",
                credentials: "same-origin",
            });
            if (signal?.aborted) return false;
            if (!response.ok) {
                onHttpError?.(response.status);
                throw new Error(`HTTP ${response.status}`);
            }
            const html = await response.text();
            if (signal?.aborted) return false;
            if (verifyTask) {
                if (container.closest("[data-task-card]")?.dataset.taskCard !== verifyTask) return false;
                const replacement = document.createElement("template");
                replacement.innerHTML = html;
                const view = replacement.content.querySelector("[data-task-results-view]");
                if (response.redirected || !view || view.dataset.resultsTaskId !== verifyTask ||
                    (view.dataset.resultsSelectedRun || "") !== (selectedRunId || "")) {
                    throw new Error("Unexpected task results response");
                }
                container.replaceChildren(replacement.content);
            } else {
                container.innerHTML = html;
            }
            container.dispatchEvent(new Event('shell:popover-mount', { bubbles: true }));
            initPostsPagers(container);
            if (typeof onLoaded === "function") {
                onLoaded();
            }
            return true;
        } catch (err) {
            if (signal?.aborted || err?.name === "AbortError") return false;
            renderResultsError(
                container,
                "Не удалось загрузить результаты задачи.",
                resultsFallbackUrl(resultsUrl, verifyTask ? "" : selectedRunId)
            );
            return false;
        }
    }

    function resetModalHeader(fallbackTitle, fallbackCardHref) {
        if (modalTitle) modalTitle.textContent = fallbackTitle || "Загрузка…";
        if (modalEditLink) {
            modalEditLink.hidden = true;
            modalEditLink.removeAttribute("href");
        }
        if (modalCardLink) {
            modalCardLink.href = fallbackCardHref || "/web/tasks";
        }
    }

    function syncModalHeaderFromView(fallbackTitle, fallbackCardHref) {
        const view = modalBody ? modalBody.querySelector("[data-task-results-view]") : null;
        if (!view) return;
        const resolvedTitle = view.getAttribute("data-results-task-title") || fallbackTitle || "Результаты задачи";
        // The loaded server view owns edit rights; a trigger hint cannot grant them.
        const resolvedEditHref = view.getAttribute("data-results-edit-href") || "";
        const resolvedCardHref = view.getAttribute("data-results-card-href") || fallbackCardHref || "/web/tasks";

        if (modalTitle) modalTitle.textContent = resolvedTitle;
        if (modalEditLink) {
            modalEditLink.hidden = !resolvedEditHref;
            if (resolvedEditHref) {
                modalEditLink.href = resolvedEditHref;
            } else {
                modalEditLink.removeAttribute("href");
            }
        }
        if (modalCardLink) {
            modalCardLink.href = resolvedCardHref;
        }
    }

    async function loadResultsIntoModal(resultsUrl, { title, cardHref, runId, taskId, workspaceId, csrf } = {}) {
        if (!modal || !modalBody) return;
        clearAckNotice(modalBody);
        const safeTitle = title !== undefined && title !== "" ? title : modalTitle?.textContent || "Загрузка…";
        const safeCardHref = cardHref !== undefined && cardHref !== "" ? cardHref : modalCardLink?.getAttribute("href") || "/web/tasks";
        resetModalHeader(safeTitle, safeCardHref);
        if (activeController) {
            activeController.abort();
        }
        activeController = new AbortController();
        const signal = activeController.signal;
        try {
            const loaded = await loadResultsPartial(modalBody, resultsUrl, {
                signal,
                selectedRunId: runId,
                onLoaded: () => {
                    modalBody.scrollTop = 0;
                },
            });
            if (!loaded || signal.aborted) return;
            const view = modalBody.querySelector("[data-task-results-view]");
            const marker = view?.getAttribute("data-results-selected-run") || "";
            const viewTask = view?.getAttribute("data-results-task-id") || "";
            const hasSelectedRun = runId !== undefined && runId !== null && String(runId) !== "";
            const expectedTask = taskId !== undefined && taskId !== null && String(taskId) !== "" ? String(taskId) : "";
            if (!view || (expectedTask && viewTask !== expectedTask) || (hasSelectedRun && marker !== String(runId))) {
                renderResultsError(
                    modalBody,
                    "Не удалось подтвердить выбранный запуск задачи.",
                    resultsFallbackUrl(resultsUrl, runId)
                );
                return;
            }
            syncModalHeaderFromView(title, cardHref);
            if (hasSelectedRun) {
                const ackUrl =
                    view.getAttribute("data-results-ack-url") ||
                    (workspaceId
                        ? `/web/today/results/${encodeURIComponent(String(workspaceId))}/${encodeURIComponent(String(runId))}/seen`
                        : "");
                const ackCsrf = view.getAttribute("data-results-ack-csrf") || csrf || "";
                const ackTask = view.getAttribute("data-results-ack-task") || taskId || "";
                if (ackUrl && ackCsrf && ackTask) {
                    await acknowledgeRun({
                        url: ackUrl,
                        csrf: ackCsrf,
                        taskId: ackTask,
                        runId,
                        scope: modalBody,
                        signal,
                        onSuccess: () => markFreshRunSeen(runId),
                    });
                }
            }
        } finally {
            if (activeController?.signal === signal) activeController = null;
        }
    }

    const embeddedRequests = new WeakMap();

    async function loadEmbeddedResultsPanel(panel, { force = false, runId } = {}) {
        if (!panel) return;
        const resultsUrl = panel.getAttribute("data-task-results-panel");
        if (!resultsUrl) return;
        const state = panel.dataset.resultsState || "";
        const picked = runId !== undefined;
        if (!picked && (state === "loading" || (!force && state === "loaded"))) return;
        if (picked && runId && !/^[1-9]\d*$/.test(runId)) return;
        const currentView = panel.querySelector("[data-task-results-view]");
        const verifyTask = panel.closest("[data-task-card]")?.dataset.taskCard || "";
        if (picked && !verifyTask) return;
        let selectedRunId = runId ?? panel.dataset.resultsFilterRun ??
            currentView?.getAttribute("data-results-selected-run") ?? "";
        const status = panel.parentElement.querySelector("[data-task-results-filter-status]");
        if (picked && status) {
            status.textContent = "Загружаем результаты…";
            status.hidden = false;
        }
        embeddedRequests.get(panel)?.abort();
        const controller = new AbortController();
        embeddedRequests.set(panel, controller);
        panel.dataset.resultsState = "loading";
        panel.setAttribute("aria-busy", "true");
        let httpError;
        let ok = await loadResultsPartial(panel, resultsUrl, {
            signal: controller.signal,
            selectedRunId,
            verifyTask,
            onHttpError: code => { httpError = code; },
        });
        if (embeddedRequests.get(panel) !== controller) return;

        // The run route can return 404 both for no visible result and for a
        // missing/revoked task. Only a fresh, scoped read may show results again.
        const fallbackToAll = picked && !ok && Boolean(selectedRunId) && httpError === 404;
        if (fallbackToAll) {
            selectedRunId = "";
            if (status) status.textContent = "Результаты этого запуска недоступны. Проверяем все запуски…";
            ok = await loadResultsPartial(panel, resultsUrl, {
                signal: controller.signal,
                selectedRunId,
                verifyTask,
            });
            if (embeddedRequests.get(panel) !== controller) return;
        }

        embeddedRequests.delete(panel);
        panel.removeAttribute("aria-busy");
        panel.dataset.resultsState = ok ? "loaded" : "error";
        if (!picked) return;
        if (ok) panel.dataset.resultsFilterRun = selectedRunId;
        else delete panel.dataset.resultsFilterRun;
        if (status) {
            status.hidden = ok && !fallbackToAll;
            if (!ok) status.textContent = "Результаты задачи недоступны.";
            else if (fallbackToAll) status.textContent = "Результаты этого запуска недоступны. Показаны все доступные запуски.";
        }
        panel.dispatchEvent(new CustomEvent("task-results:filter-applied", {
            bubbles: true,
            detail: { runId: ok ? selectedRunId : null },
        }));
    }

    document.addEventListener("task-results:load", (event) => {
        const panel =
            event.target?.closest?.("[data-task-results-panel]") || document.querySelector("[data-task-results-panel]");
        if (panel) loadEmbeddedResultsPanel(panel, { runId: event.detail?.runId });
    });

    document.querySelectorAll("[data-task-results-panel]").forEach((panel) => {
        if (!panel.closest("[hidden]")) {
            loadEmbeddedResultsPanel(panel);
        }
    });

    initPostsPagers(document);

    function openResultsModal(resultsUrl, options = {}, triggerEl = null) {
        if (!modal || typeof modal.showModal !== "function") {
            const fallback = new URL(resultsUrl, window.location.origin);
            if (options.runId) fallback.searchParams.set("run_id", String(options.runId));
            window.location.assign(fallback.pathname + fallback.search);
            return;
        }
        const calendarModal = document.querySelector("[data-calendar-task-dialog][open]");
        if (calendarModal && typeof calendarModal.close === "function") {
            calendarModal.close();
        }
        opener = triggerEl || document.activeElement;
        resetModalHeader(options.title, options.cardHref);
        if (!modal.open) {
            modal.showModal();
        }
        loadResultsIntoModal(resultsUrl, options);
    }

    function closeResultsModal() {
        if (activeController) {
            activeController.abort();
            activeController = null;
        }
        clearAckNotice(modalBody);
        disconnectPagers(modalBody);
        if (modal && modal.open) {
            modal.close();
        }
    }

    function isAllowedVkPlayerUrl(raw) {
        if (typeof raw !== "string" || !raw) return false;
        try {
            const url = new URL(raw);
            return (
                url.protocol === "https:" &&
                (url.hostname === "vk.com" || url.hostname === "vkvideo.ru") &&
                url.pathname === "/video_ext.php" &&
                Boolean(url.searchParams.get("oid")) &&
                Boolean(url.searchParams.get("id"))
            );
        } catch (_) {
            return false;
        }
    }

    function stopActiveMedia() {
        if (videoResolveController) {
            videoResolveController.abort();
            videoResolveController = null;
        }
        if (lightboxImg) {
            lightboxImg.onload = null;
            lightboxImg.onerror = null;
            lightboxImg.hidden = true;
            lightboxImg.removeAttribute("src");
        }
        if (lightboxVideoSlot) {
            lightboxVideoSlot.querySelectorAll("video").forEach((videoEl) => {
                videoEl.pause();
                videoEl.removeAttribute("src");
                videoEl.load();
            });
            lightboxVideoSlot.replaceChildren();
            lightboxVideoSlot.hidden = true;
        }
        if (lightboxLoading) {
            lightboxLoading.hidden = true;
        }
    }

    function preloadNeighborImages(idx) {
        if (galleryItems.length <= 1) return;
        const n = galleryItems.length;
        [(idx + 1) % n, (idx - 1 + n) % n].forEach((neighborIdx) => {
            const item = galleryItems[neighborIdx];
            if (item && item.type === "image" && item.src) {
                const img = new Image();
                img.referrerPolicy = "no-referrer";
                img.src = item.src;
            }
        });
    }

    function renderSlideFallback(slide, message) {
        if (!lightboxVideoSlot) return;
        const box = document.createElement("div");
        box.className = "results-lightbox-fallback";
        if (slide.poster) {
            const poster = document.createElement("img");
            poster.className = "results-lightbox-fallback-poster";
            poster.src = slide.poster;
            poster.alt = slide.label || "Кадр видео";
            poster.referrerPolicy = "no-referrer";
            box.append(poster);
        }
        const text = document.createElement("p");
        text.className = "results-lightbox-fallback-text";
        text.textContent = message || "Видео недоступно во встроенном плеере.";
        box.append(text);

        const externalHref = slide.page || slide.src;
        if (externalHref) {
            const link = document.createElement("a");
            link.className = "results-lightbox-fallback-link";
            link.href = externalHref;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent =
                slide.type === "image"
                    ? "Открыть оригинал ↗"
                    : slide.page && /vk\.com|vkvideo\.ru/i.test(slide.page)
                      ? "Открыть в VK ↗"
                      : "Открыть видео ↗";
            box.append(link);
        }
        lightboxVideoSlot.replaceChildren(box);
        lightboxVideoSlot.hidden = false;
    }

    function renderThumbs() {
        if (!lightboxThumbs) return;
        if (galleryItems.length <= 1) {
            lightboxThumbs.replaceChildren();
            lightboxThumbs.hidden = true;
            return;
        }
        const frag = document.createDocumentFragment();
        galleryItems.forEach((item, idx) => {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "results-lightbox-thumb";
            btn.dataset.lightboxThumbIdx = String(idx);
            btn.setAttribute("role", "tab");
            btn.setAttribute("aria-label", item.label || `Слайд ${idx + 1}`);
            if (item.type === "image" && item.src) {
                const img = document.createElement("img");
                img.src = item.src;
                img.alt = "";
                img.loading = "lazy";
                img.referrerPolicy = "no-referrer";
                btn.append(img);
            } else if (item.poster) {
                const img = document.createElement("img");
                img.src = item.poster;
                img.alt = "";
                img.loading = "lazy";
                img.referrerPolicy = "no-referrer";
                const play = document.createElement("span");
                play.className = "results-lightbox-thumb-play";
                play.setAttribute("aria-hidden", "true");
                play.textContent = "▶";
                btn.append(img, play);
            } else {
                const ph = document.createElement("span");
                ph.className = "results-lightbox-thumb-placeholder";
                ph.setAttribute("aria-hidden", "true");
                ph.textContent = "▶";
                btn.append(ph);
            }
            frag.append(btn);
        });
        lightboxThumbs.replaceChildren(frag);
        lightboxThumbs.hidden = false;
    }

    function highlightActiveThumb(idx) {
        if (!lightboxThumbs || lightboxThumbs.hidden) return;
        lightboxThumbs.querySelectorAll("[data-lightbox-thumb-idx]").forEach((btn) => {
            const active = Number(btn.dataset.lightboxThumbIdx) === idx;
            btn.classList.toggle("is-active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
            if (active) {
                btn.scrollIntoView({ inline: "nearest", block: "nearest" });
            }
        });
    }

    function showLightboxSlide(at) {
        if (!galleryItems.length || !lightboxCounter) return;
        const token = ++slideToken;
        stopActiveMedia();

        galleryIndex = (at + galleryItems.length) % galleryItems.length;
        const slide = galleryItems[galleryIndex];

        lightboxCounter.textContent = `${galleryIndex + 1} из ${galleryItems.length}`;
        if (lightboxPrevBtn) lightboxPrevBtn.hidden = galleryItems.length <= 1;
        if (lightboxNextBtn) lightboxNextBtn.hidden = galleryItems.length <= 1;

        if (lightboxExtLink) {
            const externalHref = slide.page || slide.src;
            if (externalHref) {
                lightboxExtLink.href = externalHref;
                lightboxExtLink.textContent =
                    slide.type === "video" && slide.page ? "Открыть в VK ↗" : "Открыть оригинал ↗";
                lightboxExtLink.hidden = false;
            } else {
                lightboxExtLink.hidden = true;
                lightboxExtLink.removeAttribute("href");
            }
        }

        highlightActiveThumb(galleryIndex);
        preloadNeighborImages(galleryIndex);

        if (slide.type === "image") {
            if (!lightboxImg || !slide.src) {
                renderSlideFallback(slide, "Изображение недоступно.");
                return;
            }
            if (lightboxLoading) lightboxLoading.hidden = false;
            lightboxImg.onload = () => {
                if (token !== slideToken) return;
                if (lightboxLoading) lightboxLoading.hidden = true;
                lightboxImg.hidden = false;
            };
            lightboxImg.onerror = () => {
                if (token !== slideToken) return;
                if (lightboxLoading) lightboxLoading.hidden = true;
                lightboxImg.hidden = true;
                renderSlideFallback(slide, "Не удалось загрузить изображение.");
            };
            lightboxImg.alt = slide.label || "";
            lightboxImg.src = slide.src;
            if (lightboxImg.complete && lightboxImg.naturalWidth > 0) {
                if (lightboxLoading) lightboxLoading.hidden = true;
                lightboxImg.hidden = false;
            }
            return;
        }

        if (!lightboxVideoSlot) return;
        if (slide.src) {
            const videoEl = document.createElement("video");
            videoEl.className = "results-lightbox-video";
            videoEl.controls = true;
            videoEl.playsInline = true;
            videoEl.preload = "metadata";
            if (slide.poster) videoEl.poster = slide.poster;
            videoEl.src = slide.src;
            lightboxVideoSlot.replaceChildren(videoEl);
            lightboxVideoSlot.hidden = false;
            return;
        }

        if (slide.resolveUrl && slide.page) {
            const match = slide.page.match(/\/video(-?\d+_\d+)/);
            if (!match) {
                renderSlideFallback(slide);
                return;
            }
            const videoRef = match[1];
            const cacheKey = `${slide.resolveUrl}|${videoRef}`;

            const mountVkResult = (data) => {
                if (token !== slideToken) return;
                if (data && data.status === "ok" && isAllowedVkPlayerUrl(data.player)) {
                    const wrap = document.createElement("div");
                    wrap.className = "results-lightbox-iframe-wrap";
                    const iframe = document.createElement("iframe");
                    iframe.className = "results-lightbox-iframe";
                    iframe.src = data.player;
                    iframe.allow = "autoplay; encrypted-media; fullscreen; picture-in-picture";
                    iframe.allowFullscreen = true;
                    iframe.referrerPolicy = "no-referrer-when-downgrade";
                    iframe.title = slide.label || "Видео VK";
                    wrap.append(iframe);
                    lightboxVideoSlot.replaceChildren(wrap);
                    lightboxVideoSlot.hidden = false;
                } else {
                    renderSlideFallback(slide, data?.message);
                }
            };

            if (vkPlayerCache.has(cacheKey)) {
                mountVkResult(vkPlayerCache.get(cacheKey));
                return;
            }

            if (lightboxLoading) lightboxLoading.hidden = false;
            videoResolveController = new AbortController();
            const sep = slide.resolveUrl.includes("?") ? "&" : "?";
            fetch(`${slide.resolveUrl}${sep}video=${encodeURIComponent(videoRef)}`, {
                headers: { Accept: "application/json" },
                credentials: "same-origin",
                signal: videoResolveController.signal,
            })
                .then(async (response) => {
                    if (!response.ok) return { status: "unavailable" };
                    return await response.json();
                })
                .then((data) => {
                    if (token !== slideToken) return;
                    if (lightboxLoading) lightboxLoading.hidden = true;
                    vkPlayerCache.set(cacheKey, data);
                    mountVkResult(data);
                })
                .catch((err) => {
                    if ((err && err.name === "AbortError") || token !== slideToken) return;
                    if (lightboxLoading) lightboxLoading.hidden = true;
                    renderSlideFallback(slide);
                });
            return;
        }

        renderSlideFallback(slide);
    }

    function slideFromNode(node) {
        const type = node.getAttribute("data-lightbox-type") === "video" ? "video" : "image";
        return {
            type,
            src: node.getAttribute("data-lightbox-src") || "",
            page: node.getAttribute("data-lightbox-page") || "",
            poster: node.getAttribute("data-lightbox-poster") || "",
            resolveUrl: node.getAttribute("data-lightbox-video-resolve-url") || "",
            label: node.getAttribute("data-lightbox-label") || "",
        };
    }

    function openLightbox(triggerEl) {
        if (!lightbox || !triggerEl || typeof lightbox.showModal !== "function") return;
        const group = triggerEl.getAttribute("data-lightbox-group");
        const scopeRoot = triggerEl.closest("[data-task-results-view]") || document;
        const nodes = group
            ? Array.from(scopeRoot.querySelectorAll("[data-lightbox-group]")).filter(
                  (node) => node.getAttribute("data-lightbox-group") === group
              )
            : [triggerEl];

        const activeNodes = nodes.length ? nodes : [triggerEl];
        galleryItems = activeNodes.map(slideFromNode);
        const initialIdx = Math.max(0, activeNodes.indexOf(triggerEl));

        lightboxOpener = triggerEl;
        renderThumbs();
        showLightboxSlide(initialIdx);
        lightbox.showModal();
        lightboxCloseBtn?.focus();
    }

    function closeLightbox() {
        stopActiveMedia();
        if (lightbox && lightbox.open) {
            lightbox.close();
        }
    }

    document.addEventListener("click", (event) => {
        const trigger = event.target.closest("a[data-task-results-open]");
        if (trigger) {
            if (
                event.defaultPrevented ||
                event.button !== 0 ||
                event.ctrlKey ||
                event.metaKey ||
                event.shiftKey ||
                event.altKey
            ) {
                return;
            }
            event.preventDefault();
            const resultsUrl = trigger.getAttribute("data-task-results-open") || trigger.href;
            openResultsModal(
                resultsUrl,
                {
                    title: trigger.getAttribute("data-task-results-title") || trigger.textContent.trim(),
                    editHref: trigger.getAttribute("data-task-edit-href") || "",
                    cardHref: trigger.getAttribute("data-task-results-card-href") || "",
                    runId: trigger.getAttribute("data-task-results-run-id") || "",
                    taskId: trigger.getAttribute("data-task-results-task-id") || "",
                    workspaceId: trigger.getAttribute("data-task-results-workspace-id") || "",
                    csrf: trigger.getAttribute("data-task-results-csrf") || "",
                },
                trigger
            );
            return;
        }

        const postsMoreBtn = event.target.closest("[data-posts-more]");
        if (postsMoreBtn) {
            event.preventDefault();
            const pager = postsMoreBtn.closest("[data-posts-pager]");
            if (pager) {
                loadNextPostsPage(pager);
            }
            return;
        }

        const postToggle = event.target.closest("[data-post-toggle]");
        if (postToggle) {
            event.preventDefault();
            const wrap = postToggle.parentElement;
            if (!wrap) return;
            const excerpt = wrap.querySelector("[data-post-excerpt]");
            const full = wrap.querySelector("[data-post-full]");
            const expanded = postToggle.getAttribute("aria-expanded") === "true";
            if (excerpt) excerpt.classList.toggle("hidden", !expanded);
            if (full) full.classList.toggle("hidden", expanded);
            postToggle.setAttribute("aria-expanded", expanded ? "false" : "true");
            const toggleLabel = postToggle.querySelector(".task-result-post-toggle-label");
            const toggleText = expanded ? "Показать все" : "Свернуть";
            if (toggleLabel) {
                toggleLabel.textContent = toggleText;
            } else {
                postToggle.textContent = toggleText;
            }
            return;
        }

        const lightboxBtn = event.target.closest("[data-lightbox-type], [data-lightbox-src]");
        if (lightboxBtn) {
            if (
                lightboxBtn.tagName === "A" &&
                (event.defaultPrevented ||
                    event.button !== 0 ||
                    event.ctrlKey ||
                    event.metaKey ||
                    event.shiftKey ||
                    event.altKey)
            ) {
                return;
            }
            event.preventDefault();
            openLightbox(lightboxBtn);
            return;
        }

        const retryBtn = event.target.closest("[data-lazy-engagement-retry]");
        if (retryBtn) {
            event.preventDefault();
            const details = retryBtn.closest("details[data-lazy-engagement-url]");
            if (details) {
                details.dataset.lazyState = "";
                loadLazyEngagement(details);
            }
            return;
        }

        const moreBtn = event.target.closest("[data-engagement-more]");
        if (moreBtn) {
            event.preventDefault();
            const body = moreBtn.closest(".task-result-engagement-body");
            if (!body) return;
            const pageSize = Number.parseInt(moreBtn.dataset.pageSize || "10", 10) || 10;
            const hiddenItems = Array.from(body.querySelectorAll("[data-engagement-item][hidden]"));
            hiddenItems.slice(0, pageSize).forEach((el) => {
                el.hidden = false;
            });
            const remaining = hiddenItems.length - Math.min(pageSize, hiddenItems.length);
            if (remaining > 0) {
                moreBtn.textContent = `Показать ещё (${remaining})`;
            } else {
                moreBtn.remove();
            }
        }
    });

    async function loadLazyEngagement(details) {
        if (!details) return;
        const url = details.getAttribute("data-lazy-engagement-url");
        const body = details.querySelector("[data-lazy-engagement-body]");
        if (!url || !body) return;
        const state = details.dataset.lazyState || "";
        if (state === "loading" || state === "loaded") return;

        details.dataset.lazyState = "loading";
        const loadingP = document.createElement("p");
        loadingP.setAttribute("role", "status");
        loadingP.textContent = "Загружаем из VK…";
        body.replaceChildren(loadingP);

        try {
            const response = await fetch(url, { headers: { Accept: "text/html" } });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            body.innerHTML = await response.text();
            details.dataset.lazyState = "loaded";
        } catch (_) {
            details.dataset.lazyState = "error";
            const errorP = document.createElement("p");
            errorP.textContent = "Не удалось загрузить данные из VK.";
            const retry = document.createElement("button");
            retry.type = "button";
            retry.className = "ui-control";
            retry.setAttribute("data-lazy-engagement-retry", "");
            retry.textContent = "Повторить";
            body.replaceChildren(errorP, retry);
        }
    }

    document.addEventListener(
        "toggle",
        (event) => {
            const details = event.target;
            if (
                details instanceof HTMLDetailsElement &&
                details.open &&
                details.hasAttribute("data-lazy-engagement-url")
            ) {
                loadLazyEngagement(details);
            }
        },
        true
    );

    document.addEventListener("submit", async (event) => {
        const toggleForm = event.target.closest?.("[data-task-digest-toggle]");
        if (toggleForm) {
            event.preventDefault();
            const toggleButton = toggleForm.querySelector("button[type=submit]");
            if (toggleButton) toggleButton.disabled = true;
            try {
                const response = await fetch(toggleForm.action, {
                    method: "POST",
                    body: new FormData(toggleForm),
                    credentials: "same-origin",
                    headers: { Accept: "application/json" },
                });
                if (!response.ok) throw new Error("digest_toggle_failed");
                if (!toggleForm.isConnected) return;
                if (modal && modal.open && modal.contains(toggleForm)) {
                    const view = toggleForm.closest("[data-task-results-view]");
                    const selectedRunId = view?.getAttribute("data-results-selected-run") || "";
                    await loadResultsIntoModal(
                        `/web/tasks/${view.dataset.resultsTaskId}/results`,
                        selectedRunId ? { runId: selectedRunId } : {}
                    );
                } else {
                    const panel = toggleForm.closest("[data-task-results-panel]");
                    if (panel) {
                        await loadEmbeddedResultsPanel(panel, { force: true });
                    } else {
                        window.location.reload();
                    }
                }
            } catch (_error) {
                showAckError(toggleForm, "Не удалось изменить рассылку. Обновите окно и попробуйте ещё раз.");
                if (toggleButton) toggleButton.disabled = false;
            }
            return;
        }
        const form = event.target.closest("[data-task-results-delete], [data-task-results-item-delete]");
        if (!form) return;
        const inModal = Boolean(modal && modal.open && modal.contains(form));
        const panel = form.closest("[data-task-results-panel]");
        if (!inModal && !panel) return;
        event.preventDefault();
        const button = form.querySelector("button[type=submit]");
        const status = form.querySelector("[data-delete-status]");
        if (button) button.disabled = true;
        try {
            const response = await fetch(form.action, {
                method: "POST",
                body: new FormData(form),
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            if (!response.ok) throw new Error("delete_failed");
            if (!form.isConnected) return;
            if (inModal && modal.open && modal.contains(form)) {
                const view = form.closest("[data-task-results-view]");
                const selectedRunId = view?.getAttribute("data-results-selected-run") || "";
                const href = `/web/tasks/${view.dataset.resultsTaskId}/results`;
                await loadResultsIntoModal(href, selectedRunId ? { runId: selectedRunId } : {});
            } else if (panel && panel.isConnected) {
                await loadEmbeddedResultsPanel(panel, { force: true });
            }
        } catch (_error) {
            const errMsg = "Не удалось удалить результаты. Обновите окно и проверьте, завершены ли запуски.";
            if (status) {
                status.textContent = errMsg;
            } else {
                showAckError(form, errMsg);
            }
            if (button) button.disabled = false;
        }
    });

    if (modalCloseBtn) {
        modalCloseBtn.addEventListener("click", closeResultsModal);
    }

    if (modal) {
        modal.addEventListener("click", (event) => {
            if (event.target !== modal || (event.clientX === 0 && event.clientY === 0)) return;
            const rect = modal.getBoundingClientRect();
            if (
                event.clientX < rect.left ||
                event.clientX > rect.right ||
                event.clientY < rect.top ||
                event.clientY > rect.bottom
            ) {
                closeResultsModal();
            }
        });
        modal.addEventListener("close", () => {
            if (activeController) {
                activeController.abort();
                activeController = null;
            }
            disconnectPagers(modalBody);
            opener?.focus();
            opener = null;
        });
    }

    if (lightbox) {
        lightboxCloseBtn?.addEventListener("click", closeLightbox);
        lightboxPrevBtn?.addEventListener("click", () => {
            if (galleryItems.length > 1) showLightboxSlide(galleryIndex - 1);
        });
        lightboxNextBtn?.addEventListener("click", () => {
            if (galleryItems.length > 1) showLightboxSlide(galleryIndex + 1);
        });
        lightboxThumbs?.addEventListener("click", (event) => {
            const thumbBtn = event.target.closest("[data-lightbox-thumb-idx]");
            if (!thumbBtn) return;
            const idx = Number.parseInt(thumbBtn.dataset.lightboxThumbIdx || "", 10);
            if (Number.isFinite(idx)) {
                showLightboxSlide(idx);
            }
        });
        lightboxViewport?.addEventListener("pointerdown", (event) => {
            if (galleryItems.length <= 1) return;
            if (event.target.closest("button, a, video, iframe")) return;
            swipeStart = { x: event.clientX, y: event.clientY, id: event.pointerId };
        });
        lightboxViewport?.addEventListener("pointerup", (event) => {
            if (!swipeStart || event.pointerId !== swipeStart.id) return;
            const dx = event.clientX - swipeStart.x;
            const dy = event.clientY - swipeStart.y;
            swipeStart = null;
            if (Math.abs(dx) >= 40 && Math.abs(dx) > Math.abs(dy) * 1.2) {
                showLightboxSlide(galleryIndex + (dx < 0 ? 1 : -1));
            }
        });
        lightboxViewport?.addEventListener("pointercancel", () => {
            swipeStart = null;
        });
        lightbox.addEventListener("click", (event) => {
            if (
                event.target === lightbox ||
                event.target === lightboxViewport ||
                event.target.classList.contains("results-media-lightbox-stage")
            ) {
                closeLightbox();
            }
        });
        lightbox.addEventListener("keydown", (event) => {
            if (galleryItems.length <= 1) return;
            if (event.key === "ArrowLeft") {
                event.preventDefault();
                showLightboxSlide(galleryIndex - 1);
            } else if (event.key === "ArrowRight") {
                event.preventDefault();
                showLightboxSlide(galleryIndex + 1);
            }
        });
        lightbox.addEventListener("close", () => {
            stopActiveMedia();
            if (lightboxOpener && lightboxOpener.isConnected) {
                lightboxOpener.focus();
            }
            lightboxOpener = null;
        });
    }

    async function initSelectedRunAck() {
        const view = document.querySelector("[data-task-results-view][data-results-ack-url]");
        if (!view) return;
        const url = view.getAttribute("data-results-ack-url");
        const csrf = view.getAttribute("data-results-ack-csrf");
        const taskId = view.getAttribute("data-results-ack-task");
        if (!url || !csrf || !taskId) return;
        const runId = view.getAttribute("data-results-selected-run") || "";
        await acknowledgeRun({
            url,
            csrf,
            taskId,
            runId,
            scope: view,
            onSuccess: () => {
                markFreshRunSeen(runId);
                view.setAttribute("data-results-ack-state", "done");
            },
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initSelectedRunAck);
    } else {
        initSelectedRunAck();
    }
})();
