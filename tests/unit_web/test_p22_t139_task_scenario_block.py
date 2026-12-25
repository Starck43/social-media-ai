"""P22-T139: task editor scenario block readability and icon-only instructions launcher."""

import os
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright

from tests.shared.template_shell import shell_perms, shell_user

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
LONG_SCENARIO = "Исправление ссылок в каталогах и СМИ, региональных новостях и партнёрских каталогах"


def render(*, scenario_name=LONG_SCENARIO):
    env = Environment(loader=FileSystemLoader(ROOT / "app/web/templates"), autoescape=True)
    env.globals.update(
        static_v=lambda path: f"/static/{path}",
        url_for=lambda name, **kw: f"/static/{kw['path']}",
        section="tasks",
        request=SimpleNamespace(query_params={"edit": "1"}),
        csrf="fixture-csrf",
        user=shell_user(id=1, username="test"),
        tenant=SimpleNamespace(id=2, name="Тестовое пространство"),
        perms=shell_perms(can_open_chat=True),
    )
    env.filters.update(human_dt=lambda value, tz=None: str(value), ui_label=str)
    task = dict(
        id=139,
        title="Арт-Сервис, Киров · Еха — план исправлений",
        description="Первая строка описания\nВторая строка описания\nТретья строка описания",
        status="todo",
        status_label="Ожидает",
        visibility="private",
        priority="medium",
        version=3,
        timezone="UTC",
        scenario_name=scenario_name,
        task_type_label="Веб-исследование",
        plan_values={"task_type": "web", "cron_expr": "@once"},
        editor_draft={},
    )
    panel = {
        "current_revision": 2,
        "draft": {"task_type": "web", "thinking_effort": "medium"},
        "focus_catalog": {
            "web": [
                {"value": str(i), "label": label}
                for i, label in enumerate(
                    ("Главные факты", "Следующие шаги", "Риски и пробелы", "Структурированная сводка")
                )
            ]
        },
        "selected_model_id": None,
        "visual_scope": {},
        "visual_scope_meta": {},
        "social_catalog": {},
        "revisions": [],
    }
    return env.get_template("web/task_hub_detail.html").render(
        task=task,
        can_manage=True,
        methodology_panel=panel,
        actions={"actions": [{"reference": "edit"}, {"reference": "open_task_chat"}], "latest_run": None},
        receipts=[],
    )


def test_scenario_block_starts_with_type_and_keeps_one_scenario_name():
    soup = BeautifulSoup(render(), "html.parser")
    block = soup.select_one("#task-editor-automation")
    header = block.select_one(".task-drawer-automation-head")
    assert header.select_one(".task-drawer-automation-title .task-hub-pill").text.strip() == "Настроено"
    assert "Веб-исследование" in header.get_text()
    scenario = block.select_one(".task-editor-fact-scenario")
    assert scenario.dt.text.strip() == "Сценарий"
    assert scenario.select_one(".task-editor-fact-scenario-name").text.strip() == LONG_SCENARIO
    toggle = scenario.select_one("[data-methodology-toggle]")
    assert toggle is not None
    assert toggle.get_text(strip=True) == ""
    assert toggle["aria-label"] == "Инструкции агента · v2"
    assert toggle["title"] == "Инструкции агента · v2"
    assert toggle["aria-controls"] == "task-methodology-sidebar"
    assert toggle.select_one("svg.ui-icon")
    assert not header.select_one("[data-methodology-toggle]")
    assert block.get_text().count(LONG_SCENARIO) == 1
    assert block.get_text().index("Веб-исследование") < block.get_text().index(LONG_SCENARIO)
    schedule = block.select_one("[data-inline-schedule]")
    assert "task-drawer-automation-schedule" in schedule["class"]
    assert schedule.select_one(".task-drawer-automation-schedule-title").text.strip() == "Расписание автозапуска"
    assert "Расписание автозапуска" not in scenario.get_text()
    description = soup.select_one("#task-edit-description")
    assert description["rows"] == "5"
    assert "task-editor-description-input" in description["class"]


def test_scenario_block_layout_with_long_title_on_desktop_and_mobile():
    markup = render()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_EXECUTABLE") or None)
        for width, dark in [(1440, False), (1440, True), (390, False), (390, True)]:
            page_markup = markup.replace("<html ", '<html class="dark" ' if dark else "<html ", 1)

            def route_handler(route):
                request = route.request
                url = request.url.split("?", 1)[0]
                if not url.startswith("https://task.test/"):
                    route.abort()
                    return
                path = url.removeprefix("https://task.test/")
                if path.startswith("static/") and path.endswith((".js", ".css")):
                    static_file = ROOT / ("app/" + path)
                    if static_file.is_file():
                        route.fulfill(
                            body=static_file.read_bytes(),
                            content_type="text/javascript" if path.endswith(".js") else "text/css",
                        )
                    else:
                        route.abort()
                elif path == "web/tasks/139":
                    route.fulfill(body=page_markup, content_type="text/html; charset=utf-8")
                else:
                    route.fulfill(status=404)

            page = browser.new_page(
                viewport={"width": width, "height": 900}, has_touch=width < 640, reduced_motion="reduce"
            )
            page.add_init_script(f"localStorage.setItem('theme', '{'dark' if dark else 'light'}')")
            page.add_init_script("localStorage.setItem('task_context_sidebar_139', 'closed')")
            requests = []
            page.on("request", lambda request: requests.append(request.method))
            page.route("**/*", route_handler)
            page.goto("https://task.test/web/tasks/139?edit=1")
            block = page.locator("#task-editor-automation")
            toggle = block.locator("[data-methodology-toggle]")
            name = block.locator(".task-editor-fact-scenario-name")
            row = block.locator(".task-editor-fact-scenario dd")
            schedule = block.locator("[data-inline-schedule]")
            description = page.locator("#task-edit-description")
            expect(block).to_be_visible()
            expect(toggle).to_have_attribute("aria-label", "Инструкции агента · v2")
            assert page.locator("html").evaluate("el => el.classList.contains('dark')") == dark

            block_box = block.bounding_box()
            toggle_box = toggle.bounding_box()
            name_box = name.bounding_box()
            row_box = row.bounding_box()
            schedule_box = schedule.bounding_box()
            description_box = description.bounding_box()

            assert block_box and toggle_box and name_box and row_box and schedule_box and description_box
            assert name_box["y"] < toggle_box["y"] + toggle_box["height"]
            assert toggle_box["y"] < name_box["y"] + name_box["height"]
            assert name_box["x"] + name_box["width"] <= toggle_box["x"] + 1
            assert toggle_box["x"] + toggle_box["width"] <= block_box["x"] + block_box["width"] + 1
            assert 0 <= toggle_box["x"] - (name_box["x"] + name_box["width"]) <= 6
            header = block.locator(".task-drawer-automation-head")
            header_box = header.bounding_box()
            assert abs(header_box["x"] - block_box["x"] - 1) <= 1
            assert abs(header_box["width"] - block_box["width"] + 2) <= 1
            background = "el => getComputedStyle(el).backgroundColor"
            assert header.evaluate(background) == schedule.evaluate(background) != "rgba(0, 0, 0, 0)"
            assert header.evaluate("el => parseFloat(getComputedStyle(el).borderBottomWidth)") == 1
            assert toggle.evaluate("el => parseFloat(getComputedStyle(el).borderLeftWidth)") == 0
            minimum_target = 44 if width < 768 else 40
            assert toggle_box["width"] >= minimum_target and toggle_box["height"] >= minimum_target
            assert block.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert schedule_box["y"] > name_box["y"] + name_box["height"]
            assert schedule.evaluate("el => parseFloat(getComputedStyle(el).borderTopWidth)") >= 1
            assert description_box["height"] >= 120
            expect(description).to_have_attribute("rows", "5")
            toggle.click()
            panel = page.locator("#task-methodology-sidebar")
            expect(panel).to_be_visible()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            chips = panel.get_by_role("group", name="Фокус анализа").locator("label")
            expect(chips).to_have_count(4)
            # Compact mode shows only active choices; verify that toggling a pill
            # does not reflow its neighbors while the full choice list is expanded.
            disclosure = panel.get_by_role("button", name="Показать все: фокус анализа")
            expect(disclosure).to_have_attribute("aria-expanded", "false")
            disclosure.click()
            expect(disclosure).to_have_attribute("aria-expanded", "true")
            geometry = """els => els.map(el => {
                const r = el.getBoundingClientRect(), p = el.parentElement.getBoundingClientRect();
                return [r.x - p.x, r.y - p.y, r.width, r.height];
            })"""
            indicator = chips.first.locator(".sc-choice-circle")
            assert indicator.bounding_box()["width"] == 16
            first = chips.first.get_by_role("checkbox")
            chips.first.scroll_into_view_if_needed()
            before = chips.evaluate_all(geometry)
            chips.first.click()
            expect(first).to_be_checked()
            assert chips.evaluate_all(geometry) == before
            first.focus()
            first.press("Space")
            expect(first).not_to_be_checked()
            assert chips.evaluate_all(geometry) == before
            assert indicator.evaluate("el => getComputedStyle(el).outlineStyle") != "none"
            assert "POST" not in requests
            page.close()
        browser.close()
