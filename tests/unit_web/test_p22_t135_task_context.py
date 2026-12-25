"""Task detail templates and real browser scripts on synthetic task/chat fixtures."""

import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import Error, expect, sync_playwright

from tests.shared.template_shell import shell_perms, shell_user

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def render(
    *,
    draft=False,
    editor=True,
    chat=True,
    query=None,
    embedded=False,
    active_run=False,
    contexts=False,
    task_version=3,
    methodology_overrides=None,
    task_overrides=None,
    methodology_state=None,
    automation=None,
):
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
        version=task_version,
        timezone="UTC",
        scenario_name="" if draft else "Проверка известных страниц",
        task_type_label="Веб-исследование",
        plan_values={} if draft else {"task_type": "web", "cron_expr": "@once"},
        editor_draft={"last_error": "Приватная диагностика"} if (editor and draft) else {},
    )
    task.update(task_overrides or {})
    if contexts:
        task["trigger"] = {"enabled": True, "schedule_label": "Ежедневно", "next_due_at": "26.12.2026 09:00"}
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
    if methodology_state is not None and methodology_state != "ready":
        panel = None
    if panel is not None and methodology_overrides:
        panel.update(methodology_overrides)
    return env.get_template("web/task_hub_detail.html").render(
        task=task,
        embedded_editor=embedded,
        can_manage=editor,
        methodology_panel=panel,
        methodology_state=methodology_state,
        automation=automation if automation is not None else {},
        actions={
            "actions": [{"reference": ref} for ref in refs],
            "latest_run": {"status": "done", "run_id": 44},
            "pending_decisions": (
                [{"label": "Синтетическое решение", "choices": ["accepted"], "reference": "fixture"}]
                if contexts
                else []
            ),
        },
        receipts=(
            [{"live": True, "run_id": 44}]
            if active_run
            else (
                [
                    {"run_id": 44, "status": "done", "effective_at": "25.12.2026 12:00"},
                    {"run_id": 45, "status": "done", "effective_at": "25.12.2026 15:00"},
                ]
                if contexts
                else []
            )
        ),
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


def test_context_uses_only_existing_task_data_and_leaves_actions_in_main():
    soup = BeautifulSoup(render(contexts=True), "html.parser")
    manage = soup.select_one('[data-hub-tab-pane="manage"]')
    assert not manage.select_one("#task-actions-heading")
    seq = [
        manage.select_one(selector)
        for selector in (
            '.task-drawer-section--actions[aria-label="Действия с задачей"]',
            "#task-decisions-card",
            "#task-messaging-card",
            "#task-management-runs",
        )
    ]
    assert all(seq)
    assert [e for e in manage.find_all(lambda x: x in seq)] == seq
    assert not soup.select_one('[aria-labelledby="task-decisions-card"].task-drawer-section')
    assert (
        soup.select_one('[data-task-context-tab="manage"]').get_text(strip=True) == "Следующий запуск26.12.2026 09:00"
    )
    assert soup.select_one('[data-task-context-tab="results"] [data-task-results-filter="44"]')
    assert "По задаче" not in soup.select_one("[data-task-context-panel]").get_text()
    minimal = BeautifulSoup(render(draft=True, editor=False, chat=False), "html.parser")
    assert not minimal.select_one("[data-task-context-toggle], [data-task-context-panel]")


@pytest.mark.parametrize(
    ("width", "dark", "embedded"),
    [(1440, False, False), (1440, True, True), (390, False, False), (390, True, True)],
)
def test_detail_panel_switches_tabs_saves_draft_selection_and_reuses_dock_questions(width, dark, embedded):
    received = []
    args = {"contexts": True}
    start = render(**args)
    wrapper = start.replace(
        '<header class="shell-page-heading">',
        '<a href="/web/tasks/135?edit=1" data-unified-task-editor>Открыть карточку</a><header class="shell-page-heading">',
    )
    iframe = render(**args, query={"edit": "1", "embedded": "1"}, embedded=True)

    def route_handler(route):
        req = route.request
        url = urlsplit(req.url)
        tailwind = os.environ.get("T153_TAILWIND_JS")
        if url.netloc == "cdn.tailwindcss.com" and tailwind:
            route.fulfill(path=tailwind, content_type="text/javascript")
            return
        if url.netloc != "task.test":
            route.abort()
            return
        received.append((req.method, req.url))
        path = url.path.lstrip("/")
        if path.startswith("static/") and path.endswith((".js", ".css")):
            f = ROOT / ("app/" + path)
            if f.is_file():
                route.fulfill(
                    body=f.read_bytes(), content_type="text/javascript" if path.endswith(".js") else "text/css"
                )
            else:
                route.abort()
        elif path.startswith("web/chat"):
            route.fulfill(body=chat_fixture(), content_type="text/html; charset=utf-8")
        elif path.endswith("/results"):
            selected_run = parse_qs(url.query).get("run_id", [""])[0]
            if selected_run == "45":
                route.fulfill(status=404)
                return
            body = (
                f'<div data-task-results-view data-results-task-id="135" data-results-selected-run="{selected_run}">'
                f"<p>Проверенный результат: {selected_run or 'все'}</p></div>"
            )
            route.fulfill(body=body, content_type="text/html; charset=utf-8")
        elif path == "web/tasks/135":
            route.fulfill(body=iframe if "embedded" in url.query else start, content_type="text/html; charset=utf-8")
        elif path == "web/tasks":
            route.fulfill(body=wrapper, content_type="text/html; charset=utf-8")
        else:
            route.fulfill(status=404)

    narrow = width < 640
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": 850}, has_touch=narrow, reduced_motion="reduce")
        page.set_default_timeout(7000)
        page.add_init_script(f"localStorage.setItem('theme', '{'dark' if dark else 'light'}')")
        page.add_init_script("localStorage.setItem('task_context_sidebar_135', 'open')")
        page.route("**/*", route_handler)
        if embedded:
            page.goto("https://task.test/web/tasks")
            page.get_by_role("link", name="Открыть карточку").click()
            card = page.frame_locator("[data-unified-editor-dialog] > iframe")
            toggle = page.locator("[data-dialog-context-toggle]")
        else:
            page.goto("https://task.test/web/tasks/135?edit=1")
            card = page
            toggle = card.locator("[data-task-context-toggle]")
        assert card.locator("html").evaluate("el => el.classList.contains('dark')") == dark
        if embedded:
            expect(card.locator("[data-task-context-toggle]")).to_be_hidden()
        method = card.locator("[data-methodology-sidebar]")
        context = card.locator("[data-task-context-panel]")
        expect(method).to_be_hidden()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        instructions = card.locator("[data-methodology-toggle]")
        instructions.click()
        expect(method).to_be_visible()
        close = method.get_by_role("button", name="Скрыть", exact=True)
        expect(close).to_be_focused()
        if not narrow:
            expect(
                card.locator('.task-instructions-layer[aria-labelledby="task-methodology-title"][open]:not(:modal)')
            ).to_have_count(1)
            assert method.evaluate("""e => {
                const grid = e.closest("[data-task-workspace-grid]");
                const tabs = grid.querySelector(".task-drawer-tabs").getBoundingClientRect();
                return getComputedStyle(grid).borderTopWidth === "1px" &&
                    e.getBoundingClientRect().right >= grid.getBoundingClientRect().right - 1 &&
                    tabs.top > grid.getBoundingClientRect().top + 6;
            }""")
        page.keyboard.press("Escape")
        expect(method).to_be_hidden()
        expect(instructions).to_be_focused()

        textarea = card.locator("#task-edit textarea[name=description]")
        expect(textarea).to_be_visible()
        textarea.fill("Новый текст проекта")
        preset = card.locator("[data-inline-schedule] [data-sched-preset=daily]")
        preview = card.locator("[data-inline-schedule] [data-hide-manual-preview]")
        expect(preview).to_be_hidden()
        preset.click()
        expect(preview).to_be_visible()
        assert card.locator("[data-inline-schedule] [data-sched-cron]").input_value() == "0 9 * * *"

        card.get_by_role("tab", name="Управление").click()
        expect(context).to_be_hidden()
        expect(toggle).to_have_attribute("aria-label", "Открыть: Сроки выполнения")
        toggle.click()
        expect(context.get_by_text("Следующий запуск")).to_be_visible()
        layer_type = ":modal" if narrow else ":not(:modal)"
        layer = card.locator(f"#task-tab-context[open]{layer_type}")
        expect(layer).to_have_count(1)
        if narrow:
            assert card.locator("html").evaluate("e => getComputedStyle(e).overflow") == "hidden"
        page.keyboard.press("Escape")
        expect(context).to_be_hidden()
        expect(toggle).to_be_focused()

        card.get_by_role("tab", name="Результаты").click()
        expect(card.get_by_text("Проверенный результат: все")).to_be_visible()
        toggle.click()
        expect(layer).to_have_count(1)
        context.get_by_role("button", name="Запуск №44", exact=False).click()
        expect(card.get_by_text("Проверенный результат: 44")).to_be_visible()
        if narrow:
            expect(toggle).to_be_focused()
            toggle.click()
        context.get_by_role("button", name="Запуск №45", exact=False).click()
        expect(card.get_by_text("Результаты этого запуска недоступны. Показаны все доступные запуски.")).to_be_visible()
        expect(card.get_by_text("Проверенный результат: все")).to_be_visible()
        expect(card.get_by_text("Проверенный результат: 44")).to_have_count(0)
        if narrow:
            toggle.click()
        expect(context.get_by_role("button", name="Запуск №44", exact=False)).to_have_attribute("aria-pressed", "false")
        expect(context.get_by_role("button", name="Все запуски")).to_have_attribute("aria-pressed", "true")
        expect(context.get_by_role("button", name="Запуск №45", exact=False)).to_have_attribute("aria-pressed", "false")
        context.get_by_role("button", name="Все запуски").click()
        expect(card.get_by_text("Проверенный результат: все")).to_be_visible()
        if not narrow:
            # Switching tabs closes an open desktop context without clearing the dirty edit pane.
            expect(context).to_be_visible()
        card.get_by_role("tab", name="Редактировать").click()
        expect(context).to_be_hidden()
        expect(method).to_be_hidden()
        expect(textarea).to_have_value("Новый текст проекта")
        expect(preview).to_be_visible()

        card.get_by_role("tab", name="Чат с агентом").click()
        frame = card.frame_locator("[data-hub-agent-frame]")
        expect(frame.locator("textarea")).to_have_value("Мой набросок")
        toggle.click()
        questions = context.locator("[data-task-chat-suggestions] button")
        expect(questions).to_have_count(3)
        labels = questions.all_text_contents()
        questions.first.click()
        prompt = "Помоги составить план выполнения этой задачи с учётом её текущих настроек. Пока ничего не меняй."
        expect(frame.locator("textarea")).to_have_value(re.compile(r"^Мой набросок\s+" + re.escape(prompt) + r"\s*$"))
        expect(frame.get_by_role("status")).to_be_empty()
        if not narrow and context.is_visible():
            context.get_by_role("button", name="Скрыть").click()
        expect(context).to_be_hidden()
        if not embedded:
            launcher = page.locator("[data-chat-dock-toggle]")
            expect(launcher).to_be_hidden()
            card.get_by_role("tab", name="Управление").click()
            expect(launcher).to_be_visible()
            launcher.click()
            dock = page.locator("[data-chat-dock]")
            expect(dock.locator("[data-dock-suggestions] button")).to_have_text(labels)
            dock.locator("[data-dock-suggestions] button").first.click()
            assert "Помоги составить план" in dock.locator("[data-dock-input]").input_value()
        assert not any(method == "POST" for method, _ in received)
        assert any("conversation=task:135" in url for _, url in received)
        browser.close()


@pytest.mark.parametrize(
    "case", ["fresh_all", "all_404", "all_403", "all_wrong_task", "run_signin_html", "run_redirect", "race_delayed_all"]
)
def test_run_filter_revalidates_scope_and_never_reuses_stale_markup(case):
    requests = []
    delayed_all = []
    markup = render(contexts=True)

    def route_handler(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "task.test":
            return route.abort()
        if url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if url.path == "/web/tasks/135":
            return route.fulfill(body=markup, content_type="text/html; charset=utf-8")
        if url.path != "/web/tasks/135/results":
            requests.append(url.path)
            return route.fulfill(status=404)
        run_id = parse_qs(url.query).get("run_id", [""])[0]
        requests.append(("results", run_id))
        if run_id == "45":
            if case == "run_signin_html":
                return route.fulfill(body="<h2>Вход в систему</h2>", content_type="text/html; charset=utf-8")
            if case == "run_redirect":
                return route.fulfill(status=303, headers={"Location": "/web/login"})
            return route.fulfill(status=404)
        if ("results", "45") in requests and run_id == "44" and case == "race_delayed_all":
            route.fulfill(status=403)
            try:
                delayed_all.pop().fulfill(
                    body='<div data-task-results-view data-results-task-id="135">Устаревший ответ</div>',
                    content_type="text/html; charset=utf-8",
                )
            except Error:
                # An aborted intercepted request can no longer be fulfilled.
                pass
            return
        if ("results", "45") in requests and not run_id:
            if case == "race_delayed_all":
                delayed_all.append(route)
                return
            if case == "all_404":
                return route.fulfill(status=404)
            if case == "all_403":
                return route.fulfill(status=403)
            text = "Обновлённые результаты"
            target = "999" if case == "all_wrong_task" else "135"
        else:
            text = "Старый результат" if run_id else "Исходный список"
            target = "135"
        return route.fulfill(
            body=f'<div data-task-results-view data-results-task-id="{target}" data-results-selected-run="{run_id}">{text}</div>',
            content_type="text/html; charset=utf-8",
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
        page.route("**/*", route_handler)
        page.goto("https://task.test/web/tasks/135")
        page.get_by_role("tab", name="Результаты").click()
        expect(page.get_by_text("Исходный список")).to_be_visible()
        page.locator("[data-task-context-toggle]").click()
        filter_44 = page.locator('[data-task-results-filter="44"]')
        filter_44.click()
        expect(page.get_by_text("Старый результат")).to_be_visible()
        expect(filter_44).to_have_attribute("aria-pressed", "true")
        filter_45 = page.locator('[data-task-results-filter="45"]')
        if case == "race_delayed_all":
            with page.expect_request(
                lambda r: urlsplit(r.url).path == "/web/tasks/135/results" and "run_id=" not in r.url
            ):
                filter_45.click()
            filter_44.click()
        else:
            filter_45.click()

        status = page.locator("[data-task-results-filter-status]")
        if case == "fresh_all":
            expect(status).to_have_text("Результаты этого запуска недоступны. Показаны все доступные запуски.")
            expect(page.get_by_text("Обновлённые результаты")).to_be_visible()
            expect(page.locator('[data-task-results-filter=""]')).to_have_attribute("aria-pressed", "true")
        else:
            expect(status).to_have_text("Результаты задачи недоступны.")
            expect(page.locator('[data-task-results-filter][aria-pressed="true"]')).to_have_count(0)
            expect(page.get_by_text("Обновлённые результаты")).to_have_count(0)
            expect(page.get_by_text("Вход в систему")).to_have_count(0)
        expect(page.get_by_text("Старый результат")).to_have_count(0)
        expect(page.get_by_text("Устаревший ответ")).to_have_count(0)
        assert requests.count(("results", "")) == (1 if case.startswith("run_") else 2)
        assert "/web/login" not in requests
        browser.close()
