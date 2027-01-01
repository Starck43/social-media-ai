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
        "yandex_mail": "Яндекс Почта",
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
            drive_revision="fixture",
            management_only=False,
        )
    if key == "yandex_mail":
        provider = next(p for p in WORKSPACE_PROVIDERS if p.id == key)
        base.update(
            platform="email",
            card_key=key,
            title=provider.label,
            provider_forms=[provider],
            mail_count=1,
            mail_unverified=True,
            mail_attention=True,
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
                working_folder=f"disk:/{name}",
                root_access="list",
                policy_revision="fixture-revision",
            )
        )
    elif key == "yandex_mail":
        rows.append(
            dict(
                id=25,
                provider_id=key,
                label=name,
                account_login=f"{name.replace(' ', '')}@example.test",
                is_active=True,
                state="unverified",
                auth_method="oauth2",
            )
        )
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
        mailru_cloud_email="fixture@example.test",
    )
    if key == "google_drive":
        ctx["connections"][0]["drive_folders"] = [dict(id="leaf", name=name, path=[dict(id="leaf", name=name)])]
    return ctx


def bind_routes(page, ctx, key):
    env = environment()
    index = offline(env.get_template("web/settings.html").render(**ctx))
    html = env.get_template("web/_source_connect_card.html").render(
        **ctx,
        card=ctx["connections"][0],
        source_connect=key,
        service_state={"yandex_mail": "saved", "local_gateway": "unavailable"}.get(key, "connected"),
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
    assert bounds["x"] >= outer["x"] and bounds["x"] + bounds["width"] <= outer["x"] + outer["width"] + 1


@pytest.mark.parametrize(
    "key", ["yandex_calendar", "google_calendar", "yandex_disk", "google_drive", "yandex_mail", "local_gateway"]
)
@pytest.mark.parametrize(
    ("width", "theme", "long_name"),
    [(570, "dark", False), (390, "dark", False), (320, "light", True), (1440, "light", False)],
)
def test_compact_connector_rows_fit_available_width(key, width, theme, long_name):
    ctx = row_context(key, long_name)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880}, has_touch=width <= 767)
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
            "[data-calendar-connection], [data-yandex-connection], [data-workspace-connection], [data-drive-id], [data-device-list] .drive-node"
        )
        expect(rows).to_have_count(2 if key.endswith("_calendar") and long_name else 1)
        for row in rows.all():
            title = row.locator(".connector-row-title bdi, .drive-node-name bdi").first
            expect(title).to_contain_text(LONG_NAME if long_name else "AI")
            assert_within_dialog(dialog, title)
            controls = row.locator("button[data-popover-trigger], button.ui-button-icon")
            assert controls.count() >= 1
            for item in controls.all():
                assert_within_dialog(dialog, item)
                bounds = rect(item)
                if width <= 767:
                    assert bounds["height"] >= 44 and bounds["width"] >= 44
                assert item.get_attribute("aria-label")
                if not long_name and width >= 570:
                    assert abs(center(item) - center(title)) < 5, "title, access and actions should occupy one line"
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        if key.endswith("_calendar") or key == "yandex_disk":
            row = rows.last
            trigger = row.locator("button[data-popover-trigger]")
            expect(trigger).to_be_visible()
            trigger.press("Enter")
            panel = row.locator('[role="listbox"]')
            expect(panel).to_be_visible()
            assert_within_dialog(dialog, panel)
            # The options remain readable, including the longer write mode.
            for option in panel.get_by_role("option").all():
                assert_within_dialog(dialog, option)
            page.keyboard.press("Escape")
            expect(trigger).to_be_focused()
        if not long_name and width in (390, 570):
            directory = os.environ.get("SETTINGS_TEST_SCREENSHOTS_DIR")
            if directory:
                page.locator("#source-connect-title").click()
                page.screenshot(path=Path(directory) / f"connector-row-{key}-{width}-{theme}.png")
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        assert requests == [key]
        browser.close()
