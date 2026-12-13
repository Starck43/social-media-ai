/* One modal drawer. Model rows are staged locally and saved as one owner-scoped bundle. */
(() => {
  const root = document.querySelector("[data-llm-catalog]");
  if (!root) return;
  const drawer = root.querySelector(".llm-drawer");
  const confirm = root.querySelector(".llm-confirm");
  const consent = confirm.querySelector("[name=consent]");
  const panels = [...drawer.querySelectorAll("[data-panel]")];

  function openPanel(panel, row) {
    for (const item of panels) item.hidden = item !== panel;
    drawer.querySelector("h2").textContent = panel.dataset.title;
    panel.querySelectorAll("details").forEach((item) => {
      item.open = item === row;
    });
    drawer.showModal();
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
    if (
      event.target === drawer &&
      event.clientX < drawer.getBoundingClientRect().left
    )
      drawer.close();
    const button = event.target.closest("[data-llm-request]");
    if (!button) return;
    confirm.querySelector("[data-llm-target]").textContent = button
      .closest("details")
      .querySelector("b").textContent;
    consent.setAttribute("form", button.form.id);
    confirm.showModal();
  });
  confirm.querySelector("[data-llm-cancel]").onclick = () => confirm.close();
  confirm.addEventListener("close", () => {
    if (!confirm.open) consent.removeAttribute("form");
  });
  drawer.addEventListener("submit", (event) => {
    if (!event.target.matches(".llm-test")) return;
    if (event.target.elements.mode.value === "real") {
      if (!confirm.open || event.submitter !== consent)
        return event.preventDefault();
      confirm.close();
    }
  });
  const result = document.getElementById("llm-test-" + drawer.dataset.result);
  if (result) openPanel(result.closest("[data-panel]"), result);

  const providers = JSON.parse(
    root.querySelector("[data-llm-providers]").textContent
  );
  root.querySelectorAll("[data-llm-bundle]").forEach((form) => {
    const rows = form.querySelector("[data-llm-rows]");
    const add = form.querySelector("[data-llm-add]");
    const draft = form.querySelector("[data-llm-draft]");
    function refresh() {
      add.hidden =
        rows.childElementCount >= 50 || !!rows.querySelector("[data-new]");
      add.querySelector("span").textContent = rows.childElementCount
        ? "Добавить ещё модель"
        : "Добавить модель";
    }
    function stage(row) {
      const api = row.querySelector("[data-model-api]");
      const name = row.querySelector("[data-model-name]");
      if (!api.reportValidity() || !name.reportValidity()) return;
      row.querySelector("[data-name]").textContent = name.value.trim();
      row.querySelector("[data-api]").textContent = api.value.trim();
      row.open = false;
      delete row.dataset.new;
      draft.hidden = false;
      refresh();
      add.focus();
    }
    add.onclick = () => {
      const row = root
        .querySelector("[data-llm-row-template]")
        .content.firstElementChild.cloneNode(true);
      row.dataset.new = "";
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
      if (row?.hasAttribute("data-new") && event.target.closest("summary"))
        event.preventDefault();
    });
    rows.addEventListener("keydown", (event) => {
      if (
        event.key === "Enter" &&
        event.target.matches("input") &&
        !event.isComposing
      ) {
        event.preventDefault();
        stage(event.target.closest("details"));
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
      if (form.hidden) return;
      form.reset();
      draft.hidden = true;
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
        form.querySelector('[data-popover-option=""]')?.click();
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
      form.querySelector("[data-llm-key-summary]").textContent =
        provider?.has_api_key ? "Заменить API-ключ" : "Добавить API-ключ";
      manualUid = Boolean(provider);
    });
  });
})();
