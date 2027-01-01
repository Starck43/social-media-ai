"""Browser-facing IMAP tiles on the actual settings template. All transport is synthetic."""

import os
import runpy
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import ROOT, environment, offline
from tests.unit_web.test_connection_settings_attention import URL, mockup, settings_context

__source_only__ = True
expand_mail_cards = runpy.run_path(str(ROOT / "app/web/settings_connector_cards.py"))["expand_mail_cards"]


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("width", [390, 1440])
def test_mail_tiles_and_scoped_result(width, theme):
    ctx = settings_context(attention=False)
    actors = ("yandex_mail", "mailru_mail")
    rows = [
        dict(
            id=index,
            provider_id=provider,
            provider_label="Fixture",
            label=f"Account-{provider}",
            account_login=f"{provider}@example.test",
            state="unverified" if provider == "yandex_mail" else "verified",
            state_label="Сохранено" if provider == "yandex_mail" else "Проверено",
            auth_method="app_password",
            is_active=True,
            checked_at=None,
            check_detail="",
        )
        for index, provider in enumerate(actors, 1)
    ]
    ctx.update(workspace_rows=rows, workspace_connection_rows=rows, workspace_providers=WORKSPACE_PROVIDERS)
    raw = dict(
        ctx["connections"][0], platform="email", plan_allowed=True, status=None, provider_forms=WORKSPACE_PROVIDERS
    )
    env = environment()
    requests = []
    override = {}
    base_cards = ctx["connections"]

    def catalog():
        return expand_mail_cards([*base_cards, raw], rows, True)

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent")) / Path(url.path).name
            if vendor.is_file():
                return route.fulfill(path=vendor)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/settings/workspace-connections/1/check":
            assert req.method == "POST" and req.headers["x-source-connect"] == "yandex_mail"
            assert set(parse_qs(req.post_data)) == {"_csrf"}
            rows[0].update(state="verified", state_label="Проверено")
            return route.fulfill(status=303, headers={"Location": "/web/settings?tab=connections#conn-ws-email"})
        if url.path == "/web/settings":
            pid = req.headers.get("x-source-connect")
            if pid:
                assert req.headers["x-connector-surface"] == "settings"
                assert req.headers["x-app-workspace"] == "7"
                assert req.headers["x-app-user"] == "101"
                requests.append(pid)
                key = override.get("provider", pid)
                card = next(card for card in catalog() if card.get("card_key") == key)
                state = "saved" if card["mail_unverified"] else "connected" if card["mail_count"] else "add"
                body = env.get_template("web/_source_connect_card.html").render(
                    **dict(ctx, workspace_connection_rows=card["mail_accounts"]),
                    card=card,
                    source_connect=key,
                    service_state=state,
                    settings_dialog=True,
                )
            else:
                body = offline(env.get_template("web/settings.html").render(**dict(ctx, connections=catalog())))
            return route.fulfill(content_type="text/html", body=body)
        return route.fulfill(
            content_type="application/javascript",
            body="window.tailwind = {};" if url.path.endswith("/tailwind.js") else "",
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.set_default_timeout(4500)
        page.route("**/*", respond)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert page.locator("[data-mail-card]").count() == 4
        gmail = page.locator("#conn-ws-gmail")
        mailru = page.locator("#conn-ws-mailru_mail")
        custom = page.locator("#conn-ws-custom_mail")
        dialog = page.locator("#source-connect-dialog")
        assert gmail.locator(".settings-connector-mark").evaluate(
            """el => {const s=getComputedStyle(el); return s.padding==='0px' && s.borderTopWidth==='0px' &&
                s.boxShadow==='none' && el.getBoundingClientRect().width > 10;}"""
        )
        yandex_card = page.locator("#conn-ws-yandex_mail")
        expect(yandex_card.locator("[data-connector-attention-action]")).to_be_visible()
        expect(gmail.locator(".settings-connector-pill")).to_contain_text("Не подключено")
        expect(mailru.locator(".settings-connector-pill")).to_contain_text("Подключено")
        for alias in ("conn-ws-email", "add-email-account"):
            page.evaluate("hash => {location.hash=hash}", alias)
            expect(page.get_by_role("tab", name="Почта", exact=True)).to_have_attribute("aria-selected", "true")
            expect(page.locator("#conn-ws-mailru_cloud")).to_be_hidden()
            expect(page.get_by_role("searchbox")).to_have_value("")
        custom.get_by_role("button").press("Enter")
        expect(dialog.get_by_role("heading", name="Другой почтовый ящик")).to_be_visible()
        expect(dialog.locator("[name=provider_id]")).to_have_value("custom_mail")
        expect(dialog.locator("input[type=password]")).to_be_visible()
        assert dialog.bounding_box()["width"] <= min(545, width - 16)
        mockup(page, width, theme, "other-mail")
        expect(dialog).not_to_contain_text("Account-mailru")
        page.keyboard.press("Escape")
        expect(custom.get_by_role("button")).to_be_focused()

        override["provider"] = "mailru_mail"
        gmail.get_by_role("button").press("Enter")
        expect(dialog).to_contain_text("Сервис недоступен")
        page.keyboard.press("Escape")
        expect(gmail.locator("[data-source-connect]")).to_be_focused()
        override.clear()

        gmail.get_by_role("button").press("Enter")
        expect(dialog.locator("input[type=password]")).to_have_count(0)
        expect(dialog.locator('a[href*="accounts.google.com/o/oauth2"]')).to_have_count(0)
        page.keyboard.press("Escape")
        expect(gmail.locator("[data-source-connect]")).to_be_focused()

        yandex = yandex_card.locator("[data-source-connect]")
        yandex.press("Enter")
        expect(dialog.locator("[data-connector-platform=yandex_mail]")).to_be_visible()
        expect(dialog.locator(".connector-row-title bdi")).to_have_text("yandex_mail@example.test")
        expect(dialog).not_to_contain_text("mailru_mail@example.test")
        # The compact Yandex dialog edits the existing credential in its row.
        # Check the password stays collapsed until the user opens that account.
        edit = dialog.locator('[data-workspace-connection="1"] details')
        expect(edit.locator("input[type=password]")).to_be_hidden()
        menu = dialog.locator('[data-workspace-connection="1"] [data-popover-trigger]')
        menu.press("Enter")
        dialog.get_by_role("menuitem", name="Изменить подключение").click()
        expect(edit.locator("input[type=password]")).to_be_visible()
        expect(edit.locator('[name="connection_id"]')).to_have_value("1")
        primary = dialog.get_by_role("button", name="Сохранить подключение")
        assert primary.bounding_box()["width"] < dialog.bounding_box()["width"] - 95
        edit.locator("summary").press("Enter")
        mockup(page, width, theme, "yandex-mail")
        expect(edit).to_be_hidden()
        expect(menu).to_be_focused()
        menu.click()
        dialog.get_by_role("menuitem", name="Проверить доступ", exact=False).click()
        expect(dialog.locator(".connector-summary bdi")).to_have_text("yandex_mail@example.test")
        expect(dialog.locator(".connector-summary .ui-muted")).to_have_text("Только чтение писем.")
        expect(dialog.locator('form[action$="/check"]')).to_have_count(0)
        page.keyboard.press("Escape")
        expect(yandex_card.locator(".settings-connector-pill")).to_contain_text("Подключено")
        expect(page.locator("[data-connectors-attention]")).to_be_hidden()
        expect(yandex).to_be_focused()
        expect(mailru.locator(".settings-connector-pill")).to_contain_text("Подключено")
        assert requests == ["custom_mail", "gmail", "gmail", "yandex_mail", "yandex_mail"]
        assert page.url == URL + "#add-email-account"
        browser.close()
