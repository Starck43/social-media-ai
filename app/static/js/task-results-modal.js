(() => {
    const modal = document.querySelector("[data-task-results-modal]");
    const modalBody = modal ? modal.querySelector("[data-task-results-modal-body]") : null;
    const modalTitle = modal ? modal.querySelector("[data-task-results-modal-title]") : null;
    const modalEditLink = modal ? modal.querySelector("[data-results-modal-edit]") : null;
    const modalCardLink = modal ? modal.querySelector("[data-results-modal-card]") : null;
    const modalCloseBtn = modal ? modal.querySelector("[data-results-modal-close]") : null;

    const lightbox = document.querySelector("[data-results-lightbox]");
    const lightboxImg = lightbox ? lightbox.querySelector("[data-lightbox-img]") : null;
    const lightboxCounter = lightbox ? lightbox.querySelector("[data-lightbox-counter]") : null;
    const lightboxCloseBtn = lightbox ? lightbox.querySelector("[data-lightbox-close]") : null;
    const lightboxPrevBtn = lightbox ? lightbox.querySelector("[data-lightbox-prev]") : null;
    const lightboxNextBtn = lightbox ? lightbox.querySelector("[data-lightbox-next]") : null;

    let opener = null;
    let activeController = null;
    let galleryItems = [];
    let galleryIndex = 0;

    function loadingMarkup() {
        const p = document.createElement("p");
        p.className = "task-results-loading";
        p.setAttribute("role", "status");
        const spinner = document.createElement("span");
        spinner.className = "task-results-spinner";
        spinner.setAttribute("aria-hidden", "true");
        const label = document.createElement("span");
        label.textContent = "Загружаем выводы и публикации…";
        p.append(spinner, label);
        return p;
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

    async function loadResultsPartial(container, resultsUrl, { signal, onLoaded } = {}) {
        if (!container || !resultsUrl) return false;
        container.replaceChildren(loadingMarkup());
        const targetUrl = new URL(resultsUrl, window.location.origin);
        targetUrl.searchParams.set("partial", "1");

        try {
            const response = await fetch(targetUrl.href, {
                headers: { Accept: "text/html" },
                signal,
            });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            const html = await response.text();
            container.innerHTML = html;
            if (typeof onLoaded === "function") {
                onLoaded();
            }
            return true;
        } catch (err) {
            if (err && err.name === "AbortError") return false;
            renderResultsError(container, "Не удалось загрузить результаты задачи.", resultsUrl);
            return false;
        }
    }

    function syncModalHeaderFromView(fallbackTitle, fallbackEditHref, fallbackCardHref) {
        const view = modalBody ? modalBody.querySelector("[data-task-results-view]") : null;
        const resolvedTitle = view?.getAttribute("data-results-task-title") || fallbackTitle || "Результаты задачи";
        const resolvedEditHref = view?.getAttribute("data-results-edit-href") || fallbackEditHref || "";
        const resolvedCardHref = view?.getAttribute("data-results-card-href") || fallbackCardHref || "/web/tasks";

        if (modalTitle) modalTitle.textContent = resolvedTitle;
        if (modalEditLink) {
            modalEditLink.hidden = !resolvedEditHref;
            if (resolvedEditHref) {
                modalEditLink.href = resolvedEditHref;
            }
        }
        if (modalCardLink) {
            modalCardLink.href = resolvedCardHref;
        }
    }

    async function loadResultsIntoModal(resultsUrl, { title, editHref, cardHref } = {}) {
        if (!modal || !modalBody) return;
        if (activeController) {
            activeController.abort();
        }
        activeController = new AbortController();
        try {
            await loadResultsPartial(modalBody, resultsUrl, {
                signal: activeController.signal,
                onLoaded: () => {
                    syncModalHeaderFromView(title, editHref, cardHref);
                    modalBody.scrollTop = 0;
                },
            });
        } finally {
            activeController = null;
        }
    }

    async function loadEmbeddedResultsPanel(panel, { force = false } = {}) {
        if (!panel) return;
        const resultsUrl = panel.getAttribute("data-task-results-panel");
        if (!resultsUrl) return;
        const state = panel.dataset.resultsState || "";
        if (state === "loading" || (!force && state === "loaded")) return;
        panel.dataset.resultsState = "loading";
        const ok = await loadResultsPartial(panel, resultsUrl, {
            onLoaded: () => {
                panel.dataset.resultsState = "loaded";
            },
        });
        if (!ok) {
            panel.dataset.resultsState = "error";
        }
    }

    document.addEventListener("task-results:load", (event) => {
        const panel = event.target?.closest?.("[data-task-results-panel]") || document.querySelector("[data-task-results-panel]");
        if (panel) {
            loadEmbeddedResultsPanel(panel);
        }
    });

    document.querySelectorAll("[data-task-results-panel]").forEach((panel) => {
        if (!panel.closest("[hidden]")) {
            loadEmbeddedResultsPanel(panel);
        }
    });

    function openResultsModal(resultsUrl, options = {}, triggerEl = null) {
        if (!modal || typeof modal.showModal !== "function") {
            window.location.assign(resultsUrl);
            return;
        }
        const calendarModal = document.querySelector("[data-calendar-task-dialog][open]");
        if (calendarModal && typeof calendarModal.close === "function") {
            calendarModal.close();
        }
        opener = triggerEl || document.activeElement;
        syncModalHeaderFromView(options.title, options.editHref, options.cardHref);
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
        if (modal && modal.open) {
            modal.close();
        }
    }

    function showLightboxImage(at) {
        if (!galleryItems.length || !lightboxImg || !lightboxCounter) return;
        galleryIndex = (at + galleryItems.length) % galleryItems.length;
        lightboxImg.src = galleryItems[galleryIndex];
        lightboxCounter.textContent = `${galleryIndex + 1} из ${galleryItems.length}`;
    }

    function openLightbox(src, group, triggerEl) {
        if (!lightbox || !lightboxImg || typeof lightbox.showModal !== "function") return;
        const scopeRoot = triggerEl ? (triggerEl.closest("[data-task-results-view]") || document) : document;
        const nodes = group
            ? Array.from(scopeRoot.querySelectorAll("[data-lightbox-group]")).filter(
                  (node) => node.getAttribute("data-lightbox-group") === group
              )
            : [];
        galleryItems = nodes
            .map((node) => node.getAttribute("data-lightbox-src"))
            .filter((value) => Boolean(value));
        if (!galleryItems.length && src) {
            galleryItems = [src];
        }
        const initialIdx = Math.max(0, galleryItems.indexOf(src));
        showLightboxImage(initialIdx);
        lightbox.showModal();
        lightboxCloseBtn?.focus();
    }

    function closeLightbox() {
        if (lightbox && lightbox.open) {
            lightbox.close();
        }
        if (lightboxImg) {
            lightboxImg.src = "";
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
                },
                trigger
            );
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

        const lightboxBtn = event.target.closest("[data-lightbox-src]");
        if (lightboxBtn) {
            event.preventDefault();
            openLightbox(
                lightboxBtn.getAttribute("data-lightbox-src"),
                lightboxBtn.getAttribute("data-lightbox-group"),
                lightboxBtn
            );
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
                    await loadResultsIntoModal(`/web/tasks/${view.dataset.resultsTaskId}/results`);
                } else {
                    const panel = toggleForm.closest("[data-task-results-panel]");
                    if (panel) {
                        await loadEmbeddedResultsPanel(panel, { force: true });
                    } else {
                        window.location.reload();
                    }
                }
            } catch (_error) {
                window.alert("Не удалось изменить рассылку. Обновите окно и попробуйте ещё раз.");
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
                const href = `/web/tasks/${view.dataset.resultsTaskId}/results`;
                await loadResultsIntoModal(href);
            } else if (panel && panel.isConnected) {
                await loadEmbeddedResultsPanel(panel, { force: true });
            }
        } catch (_error) {
            const errMsg = "Не удалось удалить результаты. Обновите окно и проверьте, завершены ли запуски.";
            if (status) {
                status.textContent = errMsg;
            } else {
                window.alert(errMsg);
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
            opener?.focus();
            opener = null;
        });
    }

    if (lightbox) {
        lightboxCloseBtn?.addEventListener("click", closeLightbox);
        lightboxPrevBtn?.addEventListener("click", () => showLightboxImage(galleryIndex - 1));
        lightboxNextBtn?.addEventListener("click", () => showLightboxImage(galleryIndex + 1));
        lightbox.addEventListener("click", (event) => {
            if (event.target === lightbox || event.target.classList.contains("results-media-lightbox-stage")) {
                closeLightbox();
            }
        });
        lightbox.addEventListener("keydown", (event) => {
            if (event.key === "ArrowLeft") {
                event.preventDefault();
                showLightboxImage(galleryIndex - 1);
            } else if (event.key === "ArrowRight") {
                event.preventDefault();
                showLightboxImage(galleryIndex + 1);
            }
        });
    }
})();
