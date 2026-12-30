"""Browser checks for social instructions and the restored raw-results disclosure."""

import ast
import asyncio
import builtins
import os
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t62_engagement_browser import _results_fixtures, _templates
from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


def _editor_options(*, analyze, scenario_create=True, existing=True):
    """Run the canonical editor catalog selector with a scoped synthetic session."""
    path = ROOT / "app/web/task_editor.py"
    fn = next(node for node in ast.parse(path.read_text()).body if getattr(node, "name", None) == "editor_options")
    session = AsyncMock()
    scenario = NS(id=17, name="Синтетический сценарий", description="", task_type="social", content_types=[])
    session.execute.return_value = [scenario] if existing else []
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    actor = AsyncMock(return_value=(2, 1, "manager"))
    permissions = MagicMock(
        side_effect=lambda resource, action: {
            ("source", "analyze"): analyze,
            ("agentscenario", "create"): scenario_create,
        }.get((resource, action), True)
    )
    imports = {
        "app.services.task_source_eligibility": NS(search_choice=AsyncMock(return_value=None)),
        "app.services.work_sources.inventory": NS(inventory_work_and_calendar_providers=AsyncMock(return_value=[])),
    }

    def import_fixture(name, *args, **kwargs):
        return imports[name] if name in imports else builtins.__import__(name, *args, **kwargs)

    scope = {
        "__builtins__": {**vars(builtins), "__import__": import_fixture},
        "ActionType": NS(VIEW="view", UPDATE="update", ANALYZE="analyze", CREATE="create"),
        "AgentScenario": MagicMock(),
        "async_session_maker": factory,
        "select": MagicMock(),
        "task_service": NS(action_actor=actor),
        "_allowed": permissions,
        "_sources": AsyncMock(return_value=[]),
        "_scenario_collection_defaults": lambda _types: {},
        "connection_options": AsyncMock(return_value=[]),
        "PLATFORMS": {"vk": "ВКонтакте"},
        "PLATFORM_SOURCE_TYPES": {},
    }
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(path), "exec"), scope)
    options = asyncio.run(scope["editor_options"]())
    permissions.assert_any_call("source", "analyze")
    actor.assert_awaited_once_with(session, "update")
    assert session.execute.await_count == int(analyze)
    assert bool(options["scenarios"]) == (analyze and existing)
    assert options["can_create_scenario"] == (analyze and scenario_create)
    return options


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_social_instruction_action_keeps_existing_permissions_and_real_setup_entry(width, theme):
    html = {}
    social = {
        "task_type_label": "Мониторинг соцсетей",
        "scenario_name": "",
        "plan_values": {"task_type": "social", "cron_expr": "@once", "platform": "vk"},
    }
    for state in ("ready", "unavailable", "denied"):
        html[state] = render(task_overrides=social, methodology_state=state)
    authorized_options = _editor_options(analyze=True, scenario_create=False)
    wizard_context = _templates().get_template("web/_task_editor_automation.html")
    wizard_html = wizard_context.render(values={}, automation=authorized_options)
    html["unconfigured"] = render(
        task_overrides=social, methodology_state="unconfigured", automation=authorized_options
    )
    html["can-create"] = render(
        task_overrides=social,
        methodology_state="unconfigured",
        automation=_editor_options(analyze=True, existing=False),
    )
    for state, options in (
        ("no-analysis-grant", _editor_options(analyze=False)),
        ("no-options", _editor_options(analyze=True, scenario_create=False, existing=False)),
    ):
        html[state] = render(task_overrides=social, methodology_state="unconfigured", automation=options)
    html["reader"] = render(task_overrides=social, methodology_state="denied", editor=False)
    html["non-social"] = render(methodology_state="unconfigured")
    html["read-only-plan"] = render(
        methodology_state="unconfigured",
        task_overrides={**social, "plan_values": {**social["plan_values"], "plan_readonly": "yes"}},
    )
    wizard_reads = []
    writes = []

    def serve(route):
        url = urlsplit(route.request.url)
        query = parse_qs(url.query)
        if route.request.method != "GET":
            writes.append(route.request.url)
            route.abort()
        elif url.netloc != "task.test":
            route.fulfill(content_type="application/javascript", body="window.tailwind={};")
        elif url.path.startswith("/static/"):
            asset = ROOT / "app" / url.path.lstrip("/")
            route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        elif url.path == "/web/tasks/135":
            route.fulfill(body=html[query["fixture"][0]], content_type="text/html; charset=utf-8")
        elif url.path == "/web/tasks/135/automation":
            wizard_reads.append(query)
            route.fulfill(body=wizard_html, content_type="text/html; charset=utf-8")
        else:
            route.fulfill(status=404)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(
            viewport={"width": width, "height": 844}, has_touch=width < 768, color_scheme=theme
        )
        context.route("**/*", serve)
        page = context.new_page()
        page.add_init_script(f"localStorage.setItem('theme','{theme}')")
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        for state in html:
            page.goto(f"https://task.test/web/tasks/135?edit=1&fixture={state}")
            header = page.locator("#task-editor-automation .task-drawer-automation-head")
            opener = header.get_by_role("button", name="Настройки инструкции")
            wizard = page.get_by_role("link", name="Мастер настройки сценария")
            if state in ("reader", "non-social"):
                expect(opener).to_have_count(0)
                expect(wizard).to_have_count(0)
                continue

            expect(header.get_by_role("button", name="Настройки сбора")).to_have_count(
                0 if state == "read-only-plan" else 1
            )
            expect(opener).to_be_visible()
            panel = page.locator("[data-methodology-sidebar]")
            expect(panel).to_be_hidden()
            if state == "unconfigured":
                page.locator("#task-edit-description").fill("Несохранённый текст")
            opener.press("Enter")
            expect(panel).to_be_visible()
            assert panel.evaluate("e => e.closest('dialog').matches(':modal')") == (width < 1024)
            expect(panel.get_by_role("button", name="Скрыть")).to_be_focused()
            if state == "ready":
                expect(panel.get_by_text("Версия v3 · используется в задаче")).to_be_visible()
            if state == "unconfigured":
                expect(wizard).to_be_visible()
                assert wizard.evaluate(
                    """a => {
                        const p = a.closest('aside').getBoundingClientRect();
                        const c = a.closest('.task-methodology-setup-content').getBoundingClientRect();
                        return Math.abs((p.left + p.right - c.left - c.right) / 2) < 2 &&
                            getComputedStyle(a.closest('.task-methodology-setup-content')).alignContent === 'center';
                    }"""
                )
                with page.expect_popup() as popup:
                    wizard.click()
                step = popup.value.locator('[data-task-step="scenario"]')
                expect(step.get_by_role("heading", name="Инструкция для агента")).to_be_visible()
                expect(step.get_by_text("Синтетический сценарий", exact=True)).to_have_count(1)
                expect(step.get_by_text("Создать и выбрать", exact=True)).to_have_count(0)
                popup.value.close()
                expect(page.locator("#task-edit-description")).to_have_value("Несохранённый текст")
            elif state == "can-create":
                expect(wizard).to_be_visible()
            else:
                expect(wizard).to_have_count(0)
            if state == "denied":
                expect(panel.get_by_text("У вас нет доступа к инструкциям сценария.")).to_be_visible()
            if state in ("no-analysis-grant", "no-options"):
                expect(panel.get_by_text("Нет доступных сценариев анализа и права создать новый.")).to_be_visible()
            if state == "unavailable":
                expect(panel.get_by_role("status")).to_contain_text("Не удалось загрузить инструкцию")
            if state == "read-only-plan":
                expect(panel.get_by_text("Тип этой автоматизации нельзя изменить в карточке задачи.")).to_be_visible()
            page.keyboard.press("Escape")
            expect(panel).to_be_hidden()
            expect(opener).to_be_focused()

        assert wizard_reads == [{"step": ["scenario"]}]
        assert not errors and not writes, (errors, writes)
        browser.close()


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_raw_results_reuse_original_circle_in_standalone_view_and_modal(width, theme):
    drawer, standalone, partial = _results_fixtures()

    def serve(route):
        url = urlsplit(route.request.url)
        if url.query == "partial=1":
            route.fulfill(body=partial, content_type="text/html; charset=utf-8")
        elif url.path.endswith("/results"):
            route.fulfill(body=standalone, content_type="text/html; charset=utf-8")
        else:
            route.fulfill(body=drawer, content_type="text/html; charset=utf-8")

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(
            viewport={"width": width, "height": 844},
            has_touch=width < 768,
            color_scheme=theme,
            reduced_motion="reduce",
        )
        page.route("http://results.test/**", serve)
        for modal in (False, True):
            page.goto("http://results.test/web/tasks" + ("" if modal else "/2/results"))
            if modal:
                page.get_by_role("link", name="Результаты").click()
            control = page.locator(".task-result-raw-summary").filter(has_text="Смотреть собранный контент")
            glyph = control.locator(".task-result-raw-chevron")
            expect(glyph).to_have_css("width", "28px")
            expect(glyph).to_have_css("height", "28px")
            expect(glyph).to_have_css("border-top-width", "1px")
            expect(glyph).to_have_css("border-radius", "50%")
            assert control.bounding_box()["height"] >= 44
            control.press("Enter")
            expect(control.locator("xpath=..")).to_have_attribute("open", "")
            expect(glyph.locator("svg")).to_have_css("transform", "matrix(-1, 0, 0, -1, 0, 0)")
            control.press("Space")
            expect(control.locator("xpath=..")).not_to_have_attribute("open", "")
            expect(control).to_be_focused()
        browser.close()
