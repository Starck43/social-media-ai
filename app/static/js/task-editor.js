(() => {
    for (const form of document.querySelectorAll("[data-task-editor]")) {
        const panels = [...form.querySelectorAll("[data-task-step]")];
        const controls = form.querySelector("[data-task-step-controls]");
        const summary = form.querySelector("[data-task-summary]");
        const title = form.elements.namedItem("title");
        const date = form.elements.namedItem("due_date");
        const time = form.elements.namedItem("due_time");
        const assignee = form.elements.namedItem("assignee_id");
        let active = "main";

        function showStep(step, focus = true) {
            const previous = active;
            active = step;
            for (const panel of panels) {
                const visibleStep = panel.dataset.taskStep;
                panel.hidden = visibleStep !== step && !(visibleStep === "options" && step !== "main");
            }

            const details = [];
            if (date.value) {
                const [year, month, day] = date.value.split("-");
                details.push([day, month, year].join(".") + (time.value ? " " + time.value : ""));
            }
            if (assignee.value) {
                details.push(assignee.selectedOptions[0].label);
            }
            summary.textContent = details.join(" · ");
            summary.hidden = !details.length;

            if (focus) {
                const target = step === "main"
                    ? controls.querySelector('[data-task-go="' + previous + '"]') || title
                    : panels.find((panel) => panel.dataset.taskStep === step)?.querySelector("h2");
                target?.focus();
            }
        }

        function validateDeadline() {
            time.setCustomValidity(time.value && !date.value ? "Укажите дату или уберите время." : "");
            return time.reportValidity();
        }

        controls.hidden = false;
        for (const back of form.querySelectorAll(".task-editor-back")) {
            back.hidden = false;
        }
        for (const button of form.querySelectorAll("[data-task-go]")) {
            button.addEventListener("click", () => {
                if (button.hasAttribute("data-task-done") && active === "timing" && !validateDeadline()) {
                    return;
                }
                showStep(button.dataset.taskGo);
            });
        }

        form.addEventListener("keydown", (event) => {
            if (event.key === "Enter" && active !== "main" && event.target.tagName === "INPUT") {
                event.preventDefault();
            }
        });
        form.addEventListener("invalid", (event) => {
            showStep(event.target.closest("[data-task-step]")?.dataset.taskStep || "main", false);
        }, true);
        form.addEventListener("submit", (event) => {
            if (time.value && !date.value) {
                event.preventDefault();
                showStep("timing");
                validateDeadline();
            }
        });
        for (const field of [date, time]) {
            field.addEventListener("input", () => time.setCustomValidity(""));
        }
        showStep(form.dataset.initialStep, false);
    }
})();
