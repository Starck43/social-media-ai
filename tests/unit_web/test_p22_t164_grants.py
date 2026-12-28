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
            # Per-task grant checkboxes are removed; rights come from workspace roles in Settings.
            expect(page.locator("[data-member-grants]")).to_have_count(0)
            # Primary assignee is always locked to the task/account owner.
            owner_chip = page.locator("[data-owner-chip]")
            expect(owner_chip).to_be_visible()
            expect(owner_chip).to_contain_text("Исполнитель")

            # Wide container places title/description on the left and deadline/assignees on the right.
            col_main = page.locator(".task-edit-col-main").bounding_box()
            col_side = page.locator(".task-edit-col-side").bounding_box()
            if width >= 1280:
                assert col_main["x"] + col_main["width"] <= col_side["x"] + 1
            else:
                assert col_side["y"] >= col_main["y"] + col_main["height"] - 1

            picker = page.locator("[data-member-picker]")
            menu = picker.locator("button")
            person = picker.locator('[name=collaborator_ids][value="34"]')
            expect(picker.locator("[data-member-summary]")).to_have_text("Соисполнитель")
            menu.press("Enter")
            picker.locator("[type=search]").fill("Коллега 34")
            person.press("Space")
            page.keyboard.press("Escape")

            chip = page.locator('[data-collab-chip="34"]')
            expect(chip).to_be_visible()
            expect(chip).to_contain_text("Коллега 34")
            expect(picker.locator("[data-member-summary]")).to_have_text("Добавить")
            assert page.locator("#task-edit").evaluate("form => new FormData(form).getAll('collaborator_ids')") == [
                "34"
            ]
            assert page.locator("[data-assignees-box]").evaluate("el => el.scrollWidth <= el.clientWidth + 1")

            # Removing directly from the inline chip unchecks the option and updates FormData.
            chip.locator('[data-collab-remove="34"]').click()
            expect(chip).to_have_count(0)
            expect(picker.locator("[data-member-summary]")).to_have_text("Соисполнитель")
            assert page.locator("#task-edit").evaluate("form => new FormData(form).getAll('collaborator_ids')") == []
            page.close()
        browser.close()
