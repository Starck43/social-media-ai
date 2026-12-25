"""Task detail templates and real browser scripts on synthetic task/chat fixtures."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.shared.template_shell import shell_perms, shell_user

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def render(*, draft=False, editor=True, chat=True, query=None, embedded=False, active_run=False):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.globals.update(
        static_v=lambda path: f"/static/{path}",
        url_for=lambda name, **kw: f"/static/{kw['path']}",
        section="tasks",
        request=SimpleNamespace(query_params=query or {"edit": "1"}),
        csrf="fixture-csrf",
        user=shell_user(id=1, username="test"),
        tenant=SimpleNamespace(id=2, name="Тестовое пространство"),
        perms=shell_perms(can_open_chat=chat),
    )
    env.filters.update(human_dt=lambda value, tz=None: str(value), ui_label=str)
    task = dict(
        id=135,
        title="Проверка источников",
        description="Синтетическая задача",
        status="todo",
        status_label="Ожидает",
        visibility="private",
        priority="medium",
        version=3,
        timezone="UTC",
        scenario_name="" if draft else "Проверка известных страниц",
        task_type_label="Веб-исследование",
        plan_values={} if draft else {"task_type": "web", "cron_expr": "@once"},
        editor_draft={"last_error": "Приватная диагностика"} if (editor and draft) else {},
    )
    refs = (["edit"] if editor else []) + (["open_task_chat"] if chat else [])
    panel = (
        {
            "current_revision": 3,
            "draft": {"task_type": "general", "thinking_effort": "medium"},
            "focus_catalog": {},
            "selected_model_id": None,
            "visual_scope": {},
            "visual_scope_meta": {},
            "social_catalog": {},
            "revisions": [],
        }
        if editor and not draft
        else None
    )
    return env.get_template("web/task_hub_detail.html").render(
        task=task,
        embedded_editor=embedded,
        can_manage=editor,
        methodology_panel=panel,
        actions={"actions": [{"reference": ref} for ref in refs], "latest_run": {"status": "done", "run_id": 44}},
        receipts=[{"live": True, "run_id": 44}] if active_run else [],
    )


def test_type_revision_badge_and_right_toggle_are_in_the_correct_blocks():
    soup = BeautifulSoup(render(), "html.parser")
    block = soup.select_one("#task-editor-automation")
    header = block.select_one(".task-drawer-automation-head")
    assert header.select_one(".task-drawer-automation-title .task-hub-pill").text.strip() == "Настроено"
    assert "Веб-исследование" in header.select_one(".task-drawer-automation-title").get_text()
    scenario = block.select_one(".task-editor-fact-scenario")
    assert scenario.dt.text.strip() == "Сценарий"
    assert scenario.select_one(".task-editor-fact-scenario-name").text.strip() == "Проверка известных страниц"
    toggle = scenario.select_one("[data-methodology-toggle]")
    assert toggle.get_text(strip=True) == ""
    assert toggle.get("aria-label") == "Инструкции агента · v3"
    assert toggle.get("title") == "Инструкции агента · v3"
    assert toggle.select_one("svg.ui-icon")
    assert block.get_text().count("Проверка известных страниц") == 1
    assert block.get_text().index("Веб-исследование") < block.get_text().index("Проверка известных страниц")
    assert not header.select_one("[data-methodology-toggle]")
    assert not soup.select_one(".task-workspace-toolbar [data-methodology-toggle]")
    assert "Расписание автозапуска" not in scenario.get_text()
    assert (
        block.select_one("[data-inline-schedule] .task-drawer-automation-schedule-title").text.strip()
        == "Расписание автозапуска"
    )
    assert soup.select_one("#task-edit-description")["rows"] == "5"
    assert soup.select_one("[data-hide-manual-preview][hidden]")
    toggle = soup.select_one(".shell-heading-tools > [data-task-context-toggle]")
    assert toggle.find_next_sibling().select_one("button.shell-bell")


def test_non_editor_does_not_inherit_hidden_setup_or_chat_launchers():
    soup = BeautifulSoup(render(draft=True, editor=False, chat=False), "html.parser")
    assert not soup.select_one("[data-hub-agent-frame]")
    assert not soup.select_one("[data-task-chat-suggestions]")
    assert not soup.select_one("[data-methodology-toggle]")
    assert not soup.select_one("[data-task-context-tab=edit]")
    assert "Приватная диагностика" not in soup.get_text()
    assert '"task_chat_authorized": false' in soup.select_one("[data-dock-context-data]").text


def chat_fixture(task_id=135):
    return f"""<!doctype html><meta charset="utf-8">
    <textarea>Мой набросок</textarea>
    <p role="status" id="status"></p>
    <script src="/static/js/chat.js"></script>
    <script>
        window.__chatConversation = {{kind:'task', task_id:{task_id}}};
        const app = chatApp();
        app.$nextTick = fn => fn();
        app.$refs = {{input: document.querySelector('textarea')}};
        for (const name of ['resizeInput','scrollToBottom','syncCardsFromState','loadWorkspaceTasks',
                            'loadWorkspacePanel','maybeScrollToBottom','initStreamRecovery','bindInput']) app[name] = () => {{}};
        app.sendMessage = () => document.getElementById('status').textContent = 'unexpected-send';
        app.init();
    </script>"""


@pytest.mark.parametrize(("width", "dark"), [(1440, False), (1440, True), (390, False), (390, True)])
def test_detail_panel_switches_tabs_saves_draft_selection_and_reuses_dock_questions(width, dark):
    received = []
    markup = render().replace("<html ", '<html class="dark" ' if dark else "<html ", 1)

    def route_handler(route):
        req = route.request
        url = req.url.split("?", 1)[0]
        if not url.startswith("https://task.test/"):
            route.abort()
            return
        received.append((req.method, req.url))
        path = url.removeprefix("https://task.test/")
        if path.startswith("static/") and path.endswith((".js", ".css")):
            f = ROOT / ("app/" + path)
            if f.is_file():
                route.fulfill(
                    body=f.read_bytes(), content_type="text/javascript" if path.endswith(".js") else "text/css"
                )
            else:
                route.abort()
        elif path.startswith("web/chat"):
            route.fulfill(body=chat_fixture(), content_type="text/html")
        elif path.endswith("/results"):
            route.fulfill(body="<p>Проверенный результат</p>", content_type="text/html")
        elif path == "web/tasks/135":
            route.fulfill(body=markup, content_type="text/html")
        else:
            route.fulfill(status=404)

    narrow = width < 640
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 850}, has_touch=narrow, reduced_motion="reduce")
        page.add_init_script(f"localStorage.setItem('theme', '{'dark' if dark else 'light'}')")
        page.route("**/*", route_handler)
        page.goto("https://task.test/web/tasks/135?edit=1")
        assert page.locator("html").evaluate("el => el.classList.contains('dark')") == dark
        toggle = page.locator("[data-task-context-toggle]")
        method = page.locator("[data-methodology-sidebar]")
        context = page.locator("[data-task-context-panel]")
        (expect(method).to_be_hidden if narrow else expect(method).to_be_visible)()
        if not narrow:
            toggle.click()
            expect(method).to_be_hidden()
        textarea = page.locator("#task-edit textarea[name=description]")
        expect(textarea).to_be_visible()
        textarea.fill("Новый текст проекта")
        preset = page.locator("[data-inline-schedule] [data-sched-preset=daily]")
        preview = page.locator("[data-inline-schedule] [data-hide-manual-preview]")
        expect(preview).to_be_hidden()
        preset.click()
        expect(preview).to_be_visible()
        assert page.locator("[data-inline-schedule] [data-sched-cron]").input_value() == "0 9 * * *"

        page.get_by_role("tab", name="Управление").click()
        expect(context).to_be_hidden()  # narrow starts closed; desktop retains the user’s preference
        toggle.click()
        expect(context.get_by_role("link", name="История запусков")).to_be_visible()
        assert context.evaluate("el => el.closest('dialog').matches(':modal')") == narrow
        if narrow:
            assert page.evaluate("getComputedStyle(document.documentElement).overflow") == "hidden"
        page.keyboard.press("Escape")
        expect(context).to_be_hidden()
        expect(toggle).to_be_focused()
        page.get_by_role("tab", name="Результаты").click()
        expect(page.get_by_text("Проверенный результат")).to_be_visible()
        toggle.click()
        expect(context.get_by_role("link", name="Открыть результаты на отдельной странице")).to_be_visible()
        page.keyboard.press("Escape")
        page.get_by_role("tab", name="Редактировать").click()
        expect(textarea).to_have_value("Новый текст проекта")
        expect(preview).to_be_visible()

        page.get_by_role("tab", name="Чат с агентом").click()
        frame = page.frame_locator("[data-hub-agent-frame]")
        expect(frame.locator("textarea")).to_have_value("Мой набросок")
        toggle.click()
        questions = context.locator("[data-task-chat-suggestions] button")
        expect(questions).to_have_count(3)
        labels = questions.all_text_contents()
        questions.first.click()
        expect(frame.locator("textarea")).to_have_value(
            "Мой набросок\n\n"
            + ("Помоги составить план выполнения этой задачи с учётом её текущих настроек. Пока ничего не меняй.")
        )
        expect(frame.get_by_role("status")).to_be_empty()
        if not narrow:
            page.keyboard.press("Escape")
            if context.is_visible():  # iframe Escape belongs to its own composer
                toggle.click()
        expect(context).to_be_hidden()
        page.locator("[data-chat-dock-toggle]").click()
        dock = page.locator("[data-chat-dock]")
        expect(dock.locator("[data-dock-suggestions] button")).to_have_text(labels)
        dock.locator("[data-dock-suggestions] button").first.click()
        assert "Помоги составить план" in dock.locator("[data-dock-input]").input_value()
        assert not any(method == "POST" for method, _ in received)
        assert any("conversation=task:135" in url for _, url in received)
        browser.close()
