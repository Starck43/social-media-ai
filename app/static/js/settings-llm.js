/* Keep the catalog usable while switching between model panels. */
(() => {
  const root = document.querySelector("[data-llm-catalog]");
  if (!root) return;
  const drawer = root.querySelector(".llm-drawer");
  const confirm = root.querySelector(".llm-confirm:not(.llm-feedback)");
  const consent = confirm.querySelector("[name=consent]");
  const panels = [...drawer.querySelectorAll("[data-panel]")];

  function openPanel(panel, row) {
    for (const item of panels) item.hidden = item !== panel;
    drawer.querySelector("h2").textContent = panel.dataset.title;
    if (!drawer.open) drawer.show();
    if (row) row.open = true;
    drawer.scrollTop = 0;
    if (row) {
      row
        .querySelector("[data-model-api], button")
        ?.focus({ preventScroll: true });
      row.scrollIntoView({ block: "center" });
    }
  }

  root.querySelectorAll("[data-llm-open]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.preventDefault(); // Keep the underlying provider disclosure unchanged.
      openPanel(
        panels.find((item) => item.dataset.panel === button.dataset.llmOpen),
        document.getElementById("llm-row-" + button.dataset.row)
      );
    });
  });
  drawer.querySelector("[data-llm-close]").onclick = () => drawer.close();
  drawer.addEventListener("click", (event) => {
    const button = event.target.closest("[data-llm-request]");
    if (!button) return;
    confirm.querySelector("[data-llm-target]").textContent = button
      .closest("[data-panel]")
      .dataset.title.replace("Проверка · ", "");
    consent.setAttribute("form", button.form.id);
    confirm.showModal();
  });
  confirm.querySelector("[data-llm-cancel]").onclick = () => confirm.close();
  confirm.addEventListener("close", () => {
    if (!confirm.open) consent.removeAttribute("form");
  });
  const feedback = root.querySelector(".llm-feedback");
  const status = feedback.querySelector("[data-feedback]");
  if (feedback.dataset.result) feedback.showModal();
  document.addEventListener("keydown", (event) => {
    if (
      event.key === "Escape" &&
      drawer.open &&
      !document.querySelector("dialog:modal") &&
      !event.defaultPrevented
    )
      drawer.close();
  });
  let pending = false;
  drawer.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches(".llm-test")) return;
    event.preventDefault();
    if (pending) return;
    const real = form.elements.mode.value === "real";
    if (real && (!confirm.open || event.submitter !== consent)) return;
    const data = new FormData(form, event.submitter);
    if (real) confirm.close();
    feedback.querySelector("h3").textContent =
      form.closest("[data-panel]").dataset.title;
    status.textContent = "Проверяем…";
    feedback.showModal();
    pending = true;
    try {
      const response = await fetch(form.action, {
        method: "POST",
        body: data,
        headers: { Accept: "application/json" },
        redirect: "error",
      });
      if (!response.ok) throw new Error();
      const result = await response.json();
      status.textContent = [
        real ? "Тестовый запрос" : "Проверка соединения",
        result.ok ? "Успешно" : "Ошибка",
        result.text,
        result.limit_hint?.message,
      ]
        .filter(Boolean)
        .join("\n");
    } catch {
      status.textContent =
        "Не удалось получить результат. Проверьте доступ и подключение.";
    } finally {
      pending = false;
      if (!feedback.open) feedback.showModal();
    }
  });

  const providers = JSON.parse(
    root.querySelector("[data-llm-providers]").textContent
  );
  root.querySelectorAll("[data-llm-bundle]").forEach((form) => {
    const rows = form.querySelector("[data-llm-rows]");
    const add = form.querySelector("[data-llm-add]");
    function refresh() {
      add.hidden = rows.childElementCount >= 50;
      add.querySelector("span").textContent = rows.childElementCount
        ? "Добавить ещё модель"
        : "Добавить модель";
    }
    rows.addEventListener("input", (event) => {
      const row = event.target.closest("details");
      row.querySelector("[data-name]").textContent =
        row.querySelector("[data-model-name]").value || "Новая модель";
      row.querySelector("[data-api]").textContent =
        row.querySelector("[data-model-api]").value;
    });
    add.onclick = () => {
      const row = root
        .querySelector("[data-llm-row-template]")
        .content.firstElementChild.cloneNode(true);

      rows.append(row);
      refresh();
      row.querySelector("input[required]").focus();
      row.scrollIntoView({ block: "center" });
    };
    rows.addEventListener("click", (event) => {
      const row = event.target.closest("[data-llm-row]");
      if (event.target.closest("[data-llm-stage]")) stage(row);
      if (event.target.closest("[data-llm-remove]")) {
        row.remove();
        refresh();
        add.focus();
      }
    });
    rows.addEventListener(
      "invalid",
      (event) => {
        event.target.closest("details").open = true;
      },
      true
    );
    refresh();
    let manualUid = false;
    drawer.addEventListener("close", () => {
      form.querySelectorAll("details").forEach((item) => (item.open = false));
      form.reset();
      form
        .querySelectorAll('[data-popover-option=""]')
        .forEach((option) => option.click());
      for (const row of [...rows.children]) {
        if (!row.querySelector("[name=model_db_id]").value) {
          row.remove();
          continue;
        }
        row.querySelector("[data-name]").textContent =
          row.querySelector("[data-model-name]").value;
        row.querySelector("[data-api]").textContent =
          row.querySelector("[data-model-api]").value;
      }
      if (form.hasAttribute("data-llm-new")) {
        manualUid = false;
        form.elements.provider_id.value = "";
      }
      refresh();
    });
    if (!form.hasAttribute("data-llm-new")) return;
    const name = form.elements.provider_name;
    const uid = form.elements.provider_uid;
    uid.addEventListener("input", () => {
      manualUid = true;
    });
    name.addEventListener("input", () => {
      if (!manualUid && !form.elements.provider_id.value) {
        uid.value = name.value
          .split(".")[0]
          .toLowerCase()
          .trim()
          .replace(/[^a-z0-9_-]+/g, "-")
          .replace(/^-+|-+$/g, "");
      }
    });
    form.elements.existing_provider?.addEventListener("input", (event) => {
      const provider = providers.find(
        (item) => String(item.id) === event.target.value
      );
      form.elements.provider_id.value = provider ? provider.id : "";
      name.value = provider ? provider.name : "";
      uid.value = provider ? provider.uid : "";
      form.elements.base_url.value = provider ? provider.base_url || "" : "";
      form.elements.api_key.value = "";
      form.elements.api_key.required = !provider?.has_api_key;
      form.querySelector("[data-key-help]").hidden = !provider?.has_api_key;
      form.elements.auth_header
        .closest("[data-shell-popover]")
        .querySelector('[data-popover-option=""]')
        .click();
      manualUid = Boolean(provider);
    });
  });
})();
