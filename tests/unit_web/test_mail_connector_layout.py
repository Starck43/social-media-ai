"""Four mailbox providers in the real Settings dialog. No OAuth, mail, or database calls."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.unit_web.test_connector_compact_rows import URL, bind_routes, row_context

__source_only__ = True


@pytest.mark.parametrize("key", ["gmail", "yandex_mail", "mailru_mail", "custom_mail"])
@pytest.mark.parametrize("width,theme", [(390, "dark"), (1440, "light")])
def test_mailboxes_share_status_row_and_non_selectable_access(width, theme, key):
    ctx = row_context(key)
    card = ctx["connections"][0]
    card.update(mail_attention=False, mail_unverified=False)
    if key != "gmail":
        ctx["workspace_connection_rows"][0].update(state="verified", account_login="team@example.test")
        if key == "custom_mail":
            ctx["workspace_connection_rows"][0]["auth_method"] = "app_password"
    else:
        card["gmail_oauth_account"] = "team@example.test"

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.set_default_timeout(5000)
        requests = bind_routes(page, ctx, key)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        opener = page.locator(f"#conn-ws-{key} [data-source-connect]")
        opener.click()
        dialog = page.locator("#source-connect-dialog")
        row = dialog.locator("[data-mail-state]")
        summary = dialog.locator(".mail-connector-summary")
        expect(summary.locator("svg")).to_have_count(1)
        expect(summary).to_be_visible()
        expect(row.locator(".connector-row-title bdi")).to_have_text("team@example.test")
        expect(row.locator(".connector-current-access")).to_have_text("Только заголовки")
        assert row.locator(".connector-summary").count() == 0
        assert row.locator(".connector-row-title").evaluate("el => getComputedStyle(el).fontWeight") == "400"
        assert row.locator("button:visible, a:visible").count() == 1
        assert dialog.locator('form[action$="/check"], form[action$="/preview"]').count() == 0
        assert dialog.locator("[data-connector-submenu], [name=access], [name=write_consent]").count() == 0

        if key == "gmail":
            assert dialog.locator('form[action$="/start"]').count() == 0  # Gmail has one API slot.
        elif key == "custom_mail":
            add = dialog.locator("[data-connector-add] summary")
            expect(add).to_have_text("Добавить ящик")
            expect(dialog.locator("[data-connector-add] input[type=password]")).to_be_hidden()
        else:
            add = dialog.locator('form[action$="/oauth/start"] button')
            expect(add).to_have_text("Добавить ящик")
            expect(add).to_have_attribute(
                "title", "Войти через Яндекс ID" if key == "yandex_mail" else "Войти через Mail.ru"
            )

        directory = os.environ.get("SETTINGS_TEST_SCREENSHOTS_DIR")
        if directory and width == 390:
            page.screenshot(path=Path(directory) / f"mail-{key}-connected-390-dark.png")
        trigger = row.locator("[data-popover-trigger]")
        trigger.click()
        panel = row.locator(".connector-menu-panel")
        expect(panel).to_be_visible()
        expect(panel.locator("[data-mail-access-info]")).to_contain_text("чтение только заголовков писем")
        if directory and width == 390:
            page.screenshot(path=Path(directory) / f"mail-{key}-menu-390-dark.png")
        panel.get_by_role("menuitem", name="Отключить", exact=True).click()
        expect(page.locator("#ui-confirm")).to_be_visible()
        page.locator("[data-confirm-cancel]").click()
        expect(trigger).to_be_focused()
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert requests == [key]
        browser.close()
