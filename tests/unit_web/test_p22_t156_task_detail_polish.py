"""Browser checks for social instructions and the restored raw-results disclosure."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t62_engagement_browser import _results_fixtures
from tests.unit_web.test_p22_t135_task_context import render

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_social_instruction_action_keeps_existing_permissions_and_real_setup_entry(width, theme):
    html = {}
    social = {
        "task_type_label": "Мониторинг соцсетей",
        "scenario_name": "",
        "plan_values": {"task_type": "social", "cron_expr": "@once", "platform": "vk"},
    }
    for state in ("ready", "unconfigured", "unavailable", "denied"):
        html[state] = render(task_overrides=social, methodology_state=state)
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
            route.fulfill(body="<h1>Сценарий анализа</h1>", content_type="text/html; charset=utf-8")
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
                expect(popup.value.get_by_role("heading", name="Сценарий анализа")).to_be_visible()
                popup.value.close()
                expect(page.locator("#task-edit-description")).to_have_value("Несохранённый текст")
            else:
                expect(wizard).to_have_count(0)
            if state == "denied":
                expect(panel.get_by_text("У вас нет доступа к инструкциям сценария.")).to_be_visible()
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
