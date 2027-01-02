"""Responsive connector rows in the actual Settings dialog (synthetic, no DB/provider)."""

import os
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True
URL = "http://fixture.test/web/settings?tab=connections"
LONG_NAME = "ОченьДлинноеНазваниеБезПробелов" * 4


def card(key):
    titles = {
        "yandex_calendar": "Яндекс Календарь",
        "google_calendar": "Google Calendar",
        "yandex_disk": "Яндекс.Диск",
        "local_gateway": "Локальный диск",
        "google_drive": "Google Диск",
        "gmail": "Gmail",
        "yandex_mail": "Яндекс Почта",
        "mailru_mail": "Почта Mail.ru",
        "custom_mail": "Другой почтовый ящик",
        "mailru_cloud": "Облако Mail.ru",
        "max": "MAX",
        "slack": "Slack",
    }
    base = dict(
        platform=key, title=titles[key], purpose="Доступ", is_oauth=False, rows=[], manual_kinds=[], plan_allowed=True
    )
    if key == "google_drive":
        base.update(
            drive_state="connected",
            drive_folders=[],
            drive_connected=True,
            drive_user=101,
            drive_workspace=7,
            drive_csrf="fixture",
            drive_grant_access="read_write",
            drive_create_limit=8192,
            drive_revision="fixture",
            management_only=False,
        )
    if key in ("yandex_mail", "mailru_mail", "custom_mail", "gmail"):
        provider = next(p for p in WORKSPACE_PROVIDERS if p.id == key)
        base.update(
            platform="email",
            card_key=key,
            title="Другой почтовый ящик" if key == "custom_mail" else provider.label,
            provider_forms=[provider],
            mail_count=1,
            mail_unverified=True,
            mail_attention=True,
        )
    if key == "gmail":
        base.update(
            mail_count=0,
            mail_attention=False,
            mail_unverified=False,
            gmail_oauth_offer=True,
            gmail_oauth_state="verified",
            gmail_oauth_tenant=7,
            gmail_oauth_actor=101,
            gmail_oauth_csrf="fixture",
        )
    return base


def row_context(key, long_name=False):
    ctx = context("connections")
    name = LONG_NAME if long_name else "AI Assistent"
    rows = []
    calendars = []
    if key.endswith("_calendar"):
        calendars.append(
            dict(
                id=25,
                provider=key,
                auth_method="oauth2",
                calendar_id="calendar-25",
                calendar_label=name,
                state="verified",
                read_only=True,
            )
        )
        rows.append(dict(id=25, provider_id=key, label=name, is_active=True, state="verified"))
        if long_name:
            calendars.append(dict(calendars[0], id=26, calendar_id="calendar-26", read_only=False))
            rows.append(dict(rows[0], id=26))
    elif key == "yandex_disk":
        rows.append(
            dict(
                id=25,
                provider_id=key,
                label=name,
                is_active=True,
                state="verified",
                working_folder=f"disk:/Projects/{name}",
                root_access="list",
                policy_revision="fixture-revision",
            )
        )
    elif key in ("yandex_mail", "mailru_mail", "custom_mail"):
        rows.append(
            dict(
                id=25,
                provider_id=key,
                label=name,
                account_login=f"{name.replace(' ', '')}@example.test",
                is_active=True,
                state="unverified",
                auth_method="app_password" if key == "custom_mail" else "oauth2",
            )
        )
    elif key in ("mailru_cloud", "slack", "max"):
        rows.append(dict(id=25, provider_id=key, label=name, is_active=True, state="verified", chat_id="42"))
    ctx.update(
        connections=[card(key)],
        request=NS(query_params={}, state=NS(tenant_id=7, web_user=NS(id=101))),
        workspace_providers=WORKSPACE_PROVIDERS,
        workspace_connection_rows=rows,
        calendar_connections=calendars,
        calendar_selected_connection_id=25,
        calendar_can_create=True,
        calendar_can_delete=True,
        calendar_can_update=True,
        google_calendar_oauth_configured=True,
        yandex_calendar_oauth_configured=True,
        yandex_calendar_write_enabled=True,
        google_calendar_revision="fixture",
        yandex_calendar_revision="fixture",
        workspace_connection_write=True,
        yandex_browse_csrf="fixture",
        yandex_oauth_configured=True,
        yandex_service_revision="fixture",
        disk_write_configured=True,
        file_catalog_enabled=True,
        yandex_mail_oauth_configured=True,
        mailru_mail_oauth_configured=True,
        mailru_cloud_email="fixture@example.test",
    )
    if key == "gmail":
        ctx["connections"][0]["gmail_oauth_account"] = f"{name.replace(' ', '')}@example.test"
    if key == "google_drive":
        ctx["connections"][0]["drive_folders"] = [
            dict(id="leaf", name=name, access="read_write", path=[dict(id="leaf", name=name)])
        ]
    return ctx


def bind_routes(page, ctx, key):
    env = environment()
    index = offline(env.get_template("web/settings.html").render(**ctx))
    html = env.get_template("web/_source_connect_card.html").render(
        **ctx,
        card=ctx["connections"][0],
        source_connect=key,
        service_state={
            "yandex_mail": "saved",
            "mailru_mail": "saved",
            "custom_mail": "saved",
            "local_gateway": "unavailable",
        }.get(key, "connected"),
        settings_dialog=True,
    )
    requests = []

    def route_request(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            body = "window.tailwind = {};" if url.path.endswith("tailwind.js") else ""
            return route.fulfill(content_type="application/javascript", body=body)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/browser-folders/selection-context" and key == "local_gateway":
            return route.fulfill(json={"user_id": 101, "tenant_id": 7})
        if url.path == "/web/settings" and request.method == "GET":
            if request.headers.get("x-source-connect"):
                assert request.headers["x-source-connect"] == key
                assert request.headers["x-connector-surface"] == "settings"
                assert request.headers["x-app-workspace"] == "7"
                assert request.headers["x-app-user"] == "101"
                requests.append(key)
                return route.fulfill(content_type="text/html", body=html)
            return route.fulfill(content_type="text/html", body=index)
        return route.abort()

    page.route("**/*", route_request)
    return requests


def rect(locator):
    return locator.bounding_box()


def center(locator):
    size = rect(locator)
    return size["y"] + size["height"] / 2


def assert_within_dialog(dialog, locator):
    bounds = rect(locator)
    outer = rect(dialog)
    assert bounds["x"] >= outer["x"] - 1 and bounds["x"] + bounds["width"] <= outer["x"] + outer["width"] + 1
    assert bounds["y"] >= outer["y"] - 1 and bounds["y"] + bounds["height"] <= outer["y"] + outer["height"] + 1


@pytest.mark.parametrize(
    "key",
    [
        "yandex_calendar",
        "google_calendar",
        "yandex_disk",
        "google_drive",
        "gmail",
        "yandex_mail",
        "local_gateway",
        "mailru_mail",
        "custom_mail",
        "mailru_cloud",
        "max",
        "slack",
    ],
)
@pytest.mark.parametrize(
    ("width", "theme", "long_name"),
    [(570, "dark", False), (390, "dark", False), (320, "light", True), (1440, "light", False)],
)
def test_compact_connector_rows_fit_available_width(key, width, theme, long_name):
    ctx = row_context(key, long_name)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(
            viewport={"width": width, "height": 480 if width == 320 else 880}, has_touch=width <= 767
        )
        page.set_default_timeout(5000)
        requests = bind_routes(page, ctx, key)
        page.goto(URL)
        page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
        if key == "local_gateway":
            page.evaluate(
                """label => {
                    window.FolderDeviceGrants = {supported: () => true, forScope: (user, workspace, verify) => ({
                        list: async () => await verify() ? [
                            {ref: "fixture", label, status: "permission-required"}
                        ] : []
                    })};
                }""",
                LONG_NAME if long_name else "AI Assistent",
            )
        opener = page.locator(f"#conn-ws-{key} [data-source-connect]")
        opener.press("Enter")
        dialog = page.locator("#source-connect-dialog")
        expect(dialog.locator(f'[data-connector-platform="{key}"]')).to_be_visible()
        rows = dialog.locator(
            "[data-calendar-connection], [data-yandex-connection], [data-workspace-connection], [data-gmail-connection], [data-drive-id], [data-device-list] .drive-node, [data-slack-connection], [data-connector-platform=max] .connector-row, [data-connector-platform=mailru_cloud] article"
        )
        expect(rows).to_have_count(2 if key.endswith("_calendar") and long_name else 1)
        directory = os.environ.get("SETTINGS_TEST_SCREENSHOTS_DIR")
        if directory and width == 390:
            page.screenshot(path=Path(directory) / f"connector-menu-{key}-closed.png")
        for row in rows.all():
            title = row.locator(".connector-row-title bdi, .drive-node-name bdi").first
            expect(title).to_contain_text(LONG_NAME if long_name else "AI")
            trigger = row.locator("[data-connector-menu] [data-popover-trigger]")
            expect(trigger).to_have_count(1)
            expect(trigger).to_be_visible()
            trigger.scroll_into_view_if_needed()
            assert_within_dialog(dialog, trigger)
            assert_within_dialog(dialog, title)
            assert rect(title)["y"] < rect(trigger)["y"] + rect(trigger)["height"]
            assert rect(title)["y"] + rect(title)["height"] > rect(trigger)["y"]
            if width <= 767:
                assert rect(trigger)["height"] >= 44 and rect(trigger)["width"] >= 44
            if long_name:
                assert title.evaluate(
                    "el => getComputedStyle(el).textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth"
                )
            assert row.locator("button:visible, a:visible").count() == 1
            trigger.click() if directory and width == 390 else trigger.press("Enter")
            panel = row.locator(".connector-menu-panel")
            expect(panel).to_be_visible()
            assert title.text_content() in panel.locator(".connector-menu-name").text_content()
            assert_within_dialog(dialog, panel)
            if key.endswith("_calendar"):
                expect(row.locator("[data-calendar-renew]")).to_have_count(0)
                expect(panel.get_by_role("menuitem", name="Синхронизировать")).to_be_visible()
                assert panel.locator('a[target="_blank"][rel*="noopener"]').count() == 1
                assert row.locator(".connector-current-access").text_content().strip() in (
                    "Только чтение",
                    "Чтение и запись",
                )
            if key == "yandex_disk":
                expect(dialog).not_to_contain_text("Какие права получит приложение")
                expect(row.locator(".connector-current-access")).to_have_text("Только названия")
                expect(panel.get_by_role("menuitem", name="Отключить папку")).to_be_visible()
            if directory and width == 390:
                page.screenshot(path=Path(directory) / f"connector-menu-{key}-open.png")
            if key.endswith("_calendar") or key == "yandex_disk":
                toggle = panel.locator("[data-connector-submenu]")
                toggle.press("Enter")
                options = panel.locator("[data-connector-options]")
                expect(options).to_be_visible()
                expect(options.locator('[aria-checked="true"]')).to_have_count(1)
                assert_within_dialog(dialog, panel)
                if directory and width == 390:
                    page.screenshot(path=Path(directory) / f"connector-menu-{key}-access.png")
                page.keyboard.press("Escape")
                expect(options).to_be_hidden()
                expect(toggle).to_be_focused()
            page.keyboard.press("Escape")
            expect(panel).to_be_hidden()
            expect(trigger).to_be_focused()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        assert requests == [key]
        browser.close()


def test_google_drive_menu_confirms_wider_scope_without_changing_current_permission():
    from urllib.parse import parse_qs

    ctx = row_context("google_drive")
    ctx["connections"][0]["drive_grant_access"] = "list"
    ctx["connections"][0]["drive_folders"][0]["access"] = "list"
    posts = []

    def authorize(route):
        posts.append(parse_qs(route.request.post_data))
        route.fulfill(content_type="text/html", body="<h1>OAuth fixture</h1>")

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 390, "height": 880})
        page.set_default_timeout(5000)
        bind_routes(page, ctx, "google_drive")
        page.route("**/web/settings/oauth/google_drive/start", authorize)
        page.goto(URL)
        # Same page fallback when native popup is unavailable.
        page.evaluate("window.open = () => null")
        page.locator("#conn-ws-google_drive [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        row = dialog.locator('[data-drive-id="leaf"]')
        expect(dialog).not_to_contain_text("Как работают права Google")
        for accept in (False, True):
            row.locator("[data-popover-trigger]").click()
            row.locator("[data-connector-submenu]").click()
            row.get_by_role("menuitemradio", name="Чтение и запись").click()
            expect(page.locator("#ui-confirm-message")).to_contain_text("доступ ко всему Диску")
            expect(row.locator(".connector-current-access")).to_have_text("Только названия")
            assert not posts
            if not accept:
                page.locator("[data-confirm-cancel]").click()
                expect(row.locator("[data-popover-value]")).to_have_value("list")
            else:
                page.locator("[data-confirm-accept]").click()
        expect(page.get_by_text("OAuth fixture")).to_be_visible()
        assert posts == [
            dict(
                _csrf=["fixture"],
                tenant_id=["7"],
                actor_id=["101"],
                revision=["fixture"],
                folder_id=["leaf"],
                access=["read_write"],
            )
        ]
        browser.close()
