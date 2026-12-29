(() => {
    "use strict";
    for (const group of document.querySelectorAll("[data-promo-choices]")) {
        const buttons = [...group.querySelectorAll("button[data-promo-choice]")];
        const panel = document.getElementById(group.dataset.promoChoices);
        if (!panel) continue;
        for (const button of buttons) {
            button.addEventListener("click", () => {
                const template = document.getElementById(button.dataset.promoChoice);
                if (!template || button.getAttribute("aria-pressed") === "true") return;
                for (const item of buttons) item.setAttribute("aria-pressed", String(item === button));
                const content = template.content.cloneNode(true);
                content.firstElementChild?.classList.add("promo-reveal");
                panel.replaceChildren(content);
            });
        }
    }
})();
