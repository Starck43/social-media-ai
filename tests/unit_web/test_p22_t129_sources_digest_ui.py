"""Source and digest UI against synthetic connector responses; no outbound traffic."""

import os
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.integrations.catalog import WORKSPACE_PROVIDERS
from app.web.source_catalog import source_service_specs
from app.web.source_connect import workspace_state
from tests.unit_web.test_p22_t48_source_management import ROOT
from tests.unit_web.test_p22_t103_source_detail import render
from tests.unit_web.test_q_24_source_services import PANEL, catalog
from tests.unit_web.test_q_33_menu_and_connect import _editor_markup

__source_only__ = True
SETTINGS = "https://app.invalid/web/settings?tab=workspace"
EDITOR = "https://app.invalid/web/tasks/new"
CONNECTION = "/web/settings/workspace-connections"


def settings_page():
    return render(
        "settings",
        section="settings",
        tab="workspace",
        tenant=NS(id=1, name="Example", slug="example", timezone="Europe/Kirov", daily_cost_limit=5),
        settings_manage=True,
        visible_tabs=["workspace"],
        channels=[
            NS(id=41, channel="telegram", kind="private", chat_id="7", is_active=True, is_digest_target=False),
            NS(id=42, channel="telegram", kind="private", chat_id="8", is_active=True, is_digest_target=True),
            NS(id=43, channel="telegram", kind="supergroup", chat_id="-100", is_active=False, is_digest_target=False),
        ],
        user=None,
    )


def test_digest_destinations_distinguish_address_from_binding_and_visibility():
    page = BeautifulSoup(settings_page(), "html.parser")
    first, second, inactive = page.select(".settings-channel")
    assert first.select_one("form")["action"].endswith("/41")
    assert second.select_one("form")["action"].endswith("/42")
    assert "ID чата 7 в мессенджере" in first.get_text(" ", strip=True)
    assert "ID чата 8 в мессенджере" in second.get_text(" ", strip=True)
    assert "Получатель — аккаунт этого личного чата." in first.get_text(" ", strip=True)
    assert "Сообщение увидят все, у кого есть доступ к этому чату или каналу." in inactive.get_text(" ", strip=True)
    assert inactive.select_one("form") is None


def test_source_services_are_catalogued_and_never_promote_unknown_or_denied_access():
    assert {spec.platform for spec in source_service_specs()} == {
        "vk",
        "telegram",
        "max",
        "email",
        "yandex_disk",
        "mailru_cloud",
    }
    page = BeautifulSoup(catalog([], email_state="add"), "html.parser")
    assert page.select_one(PANEL) is None
    assert page.select_one("[data-source-connect]") is None
    readonly = BeautifulSoup(catalog([], readonly=True), "html.parser")
    assert readonly.select_one("[data-source-connect], [href='/web/sources/new']") is None


@pytest.mark.parametrize(("width", "theme"), [(1440, "dark"), (390, "light")])
def test_destinations_and_mail_confirmation(width, theme):
    rows, steps = [], []
    settings_html, editor_html = settings_page(), _editor_markup(False)

    def respond(route):
        req = route.request
        parts = urlsplit(req.url)
        if parts.netloc != "app.invalid":
            route.abort()
            return
        asset = ROOT / "app" / parts.path[1:]
        if parts.path.startswith("/static/") and asset.is_file():
            route.fulfill(path=asset)
            return
        if req.url == SETTINGS:
            route.fulfill(content_type="text/html", body=settings_html)
            return
        if req.url == EDITOR:
            route.fulfill(content_type="text/html", body=editor_html)
            return
        assert req.headers.get("x-source-connect") == "email"
        assert parts.path in {"/web/settings", CONNECTION, f"{CONNECTION}/19/check"}
        flashes = []
        if req.method == "POST":
            values = parse_qs(req.post_data or "")
            assert values["_csrf"] == ["csrf-token"]
            if parts.path == CONNECTION:
                assert values["provider_id"] == ["mailru_mail"]
                assert values["account_login"] == ["qa@example.invalid"]
                rows.append(
                    dict(
                        id=19,
                        provider_id="mailru_mail",
                        provider_label="Mail.ru",
                        account_login="qa@example.invalid",
                        auth_method="app_password",
                        label="Synthetic inbox",
                        state="unverified",
                        state_label="Вход не проверен",
                        is_active=True,
                    )
                )
            else:
                assert parts.path == f"{CONNECTION}/19/check"
                denied = rows[0]["state"] == "unverified"
                rows[0].update(
                    state="reauth" if denied else "verified",
                    state_label="Доступ отклонён" if denied else "Вход подтверждён",
                )
                if denied:
                    flashes.append(NS(kind="error", text="Проверка входа не пройдена"))
            steps.append(parts.path)
        route.fulfill(
            content_type="text/html",
            body=render(
                "_source_connect_card",
                source_connect="email",
                service_state=workspace_state("email", rows, True),
                card=NS(plan_allowed=True, platform="email", provider_forms=WORKSPACE_PROVIDERS),
                workspace_connection_write=True,
                workspace_connection_rows=rows,
                workspace_providers=WORKSPACE_PROVIDERS,
                flashes=flashes,
            ),
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.route("**/*", respond)
        page.goto(SETTINGS)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        panel = page.locator(".settings-digest-targets")
        first = panel.get_by_role("article", name="Telegram · Личный чат ID чата 7 в мессенджере")
        second = panel.get_by_role("article", name="Telegram · Личный чат ID чата 8 в мессенджере")
        expect(first.locator('form[action="/web/settings/channels/41"]')).to_have_count(1)
        expect(second.locator('form[action="/web/settings/channels/42"]')).to_have_count(1)
        expect(first.get_by_text("Получатель — аккаунт этого личного чата.")).to_be_visible()
        expect(panel.get_by_text("Сообщение увидят все, у кого есть доступ к этому чату или каналу.")).to_be_visible()
        expect(panel.locator('form[action="/web/settings/channels/43"]')).to_have_count(0)
        assert panel.evaluate(
            "node => parseFloat(getComputedStyle(node).borderRadius) ==="
            " parseFloat(getComputedStyle(document.documentElement).fontSize) * 0.75"
        )

        page.goto(EDITOR)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        title = page.locator("#create-title")
        title.fill("Несохранённое письмо")
        page.get_by_role("button", name="Мастер настройки", exact=True).click()
        page.locator('input[name="task_type"][value="mail"]').check()
        page.locator('[data-task-step="type"] [data-task-next]').click()
        launcher = page.locator('[data-task-step="mail"] [data-source-connect="email"]')
        launcher.press("Enter")
        dialog = page.locator("#source-connect-dialog")
        mailru = dialog.locator('[data-provider="mailru_mail"]')
        mailru.locator("summary").click()
        mailru.locator('[name="account_login"]').fill("qa@example.invalid")
        mailru.locator('[name="app_password"]').fill("synthetic-only")
        mailru.get_by_role("button", name="Сохранить подключение").click()
        expect(dialog.locator('[data-service-state="saved"]')).to_be_visible()
        expect(dialog.locator(".source-connect-success")).to_have_count(0)
        dialog.get_by_role("button", name="Проверить вход по IMAP").click()
        expect(dialog.get_by_text("Проверка входа не пройдена")).to_be_visible()
        expect(dialog.locator(".source-connect-success")).to_have_count(0)
        dialog.get_by_role("button", name="Проверить вход по IMAP").click()
        expect(dialog.locator(".source-connect-success")).to_contain_text("Сервис подключён")
        expect(page).to_have_url(EDITOR)
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(launcher).to_be_focused()
        expect(title).to_have_value("Несохранённое письмо")
        assert steps == [CONNECTION, f"{CONNECTION}/19/check", f"{CONNECTION}/19/check"]
        browser.close()
