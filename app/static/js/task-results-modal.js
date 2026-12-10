(() => {
    const modal = document.querySelector("[data-task-results-modal]");
    const modalBody = modal ? modal.querySelector("[data-task-results-modal-body]") : null;
    const modalTitle = modal ? modal.querySelector("[data-task-results-modal-title]") : null;
    const modalEditBtn = modal ? modal.querySelector("[data-results-modal-edit]") : null;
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
    let currentEditHref = "";
    let currentEditTitle = "";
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

    function renderError(message, fallbackHref) {
        if (!modalBody) return;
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
        modalBody.replaceChildren(box);
    }

    function syncModalHeaderFromView(fallbackTitle, fallbackEditHref, fallbackCardHref) {
        const view = modalBody ? modalBody.querySelector("[data-task-results-view]") : null;
        const resolvedTitle = view?.getAttribute("data-results-task-title") || fallbackTitle || "Результаты задачи";
        const resolvedEditHref = view?.getAttribute("data-results-edit-href") || fallbackEditHref || "";
        const resolvedCardHref = view?.getAttribute("data-results-card-href") || fallbackCardHref || "/web/tasks";

        if (modalTitle) modalTitle.textContent = resolvedTitle;
        currentEditHref = resolvedEditHref;
        currentEditTitle = resolvedTitle;
        if (modalEditBtn) {
            modalEditBtn.hidden = !resolvedEditHref;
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
        modalBody.replaceChildren(loadingMarkup());
        const targetUrl = new URL(resultsUrl, window.location.origin);
        targetUrl.searchParams.set("partial", "1");

        try {
            const response = await fetch(targetUrl.href, {
                headers: { Accept: "text/html" },
                signal: activeController.signal,
            });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            const html = await response.text();
            modalBody.innerHTML = html;
            syncModalHeaderFromView(title, editHref, cardHref);
            modalBody.scrollTop = 0;
        } catch (err) {
            if (err && err.name === "AbortError") return;
            renderError("Не удалось загрузить результаты задачи.", resultsUrl);
        } finally {
            activeController = null;
        }
    }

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
            postToggle.textContent = expanded ? "Показать все" : "Свернуть";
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

    if (modalCloseBtn) {
        modalCloseBtn.addEventListener("click", closeResultsModal);
    }

    if (modalEditBtn) {
        modalEditBtn.addEventListener("click", () => {
            if (!currentEditHref) return;
            const href = currentEditHref;
            const title = currentEditTitle;
            const prevOpener = opener;
            closeResultsModal();
            document.dispatchEvent(
                new CustomEvent("task-editor:open", {
                    detail: { href, title, trigger: prevOpener },
                })
            );
        });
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
