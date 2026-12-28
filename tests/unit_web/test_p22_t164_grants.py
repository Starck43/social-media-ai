"""Keyboard and form behavior in the actual task editor, offline."""

import os

from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_p22_t80_task_instructions import _pages

__source_only__ = True


def test_invited_only_and_keyboard_grants():
    _, content = _pages(embedded=False, team=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chromium", executable_path=os.getenv("CHROMIUM_BIN"))
        for width, theme in ((390, "dark"), (390, "light"), (1440, "dark"), (1440, "light")):
            page = browser.new_page(viewport={"width": width, "height": 860}, color_scheme=theme)
            page.set_default_timeout(3500)
            page.route(
                "**/*",
                lambda route: (
                    route.fulfill(content_type="text/html; charset=utf-8", body=content)
                    if route.request.resource_type == "document"
                    else route.abort()
                ),
            )
            page.goto("https://tasks.invalid/web/tasks/80?edit=1")
            page.evaluate("(theme) => document.documentElement.dataset.theme = theme", theme)
            picker = page.locator("[data-member-picker]")
            menu = picker.locator("button")
            person = picker.locator('[name=collaborator_ids][value="34"]')
            group = page.locator('[data-member-grants="34"]')
            run = group.locator("[name=can_run_34]")
            edit = group.locator("[name=can_edit_queries_34]")
            expect(group).to_be_hidden()
            expect(run).to_be_disabled()
            menu.press("Enter")
            picker.locator("[type=search]").fill("Коллега 34")
            person.press("Space")
            page.keyboard.press("Escape")
            expect(group).to_be_visible()
            expect(run).not_to_be_checked()
            expect(edit).not_to_be_checked()
            run.press("Space")
            page.keyboard.press("Tab")
            expect(edit).to_be_focused()
            page.keyboard.press("Space")
            fields = """form => [...new FormData(form)].filter(([name]) => name.startsWith('can_'))"""
            assert page.locator("#task-edit").evaluate(fields) == [["can_run_34", "1"], ["can_edit_queries_34", "1"]]
            assert group.evaluate("group => group.scrollWidth <= group.clientWidth + 1")
            menu.press("Enter")
            person.press("Space")
            page.keyboard.press("Escape")
            expect(group).to_be_hidden()
            assert page.locator("#task-edit").evaluate(fields) == []
            page.close()
        browser.close()
