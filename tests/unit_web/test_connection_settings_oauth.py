"""Synthetic Settings OAuth return: provider transport or secrets are never used."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True

SETTINGS_URL = "http://fixture.test/web/settings?tab=connections"


@pytest.mark.parametrize(
    ("error", "callback_failure", "kind", "message"),
    [
        ("", False, "success", "успешно подключён"),
        ("access_denied", True, "info", "Вход через Google отменён."),
        ("server_error", True, "error", "Не удалось подтвердить OAuth"),
    ],
)
def test_google_callback_returns_to_named_settings_dialog(monkeypatch, error, callback_failure, kind, message):
    from app.services.calendar.contracts import CalendarError
    from app.services.calendar.service import calendar_service
    from app.web import settings_oauth

    received = AsyncMock(side_effect=CalendarError("fixture_fake") if callback_failure else None)
    monkeypatch.setattr(settings_oauth, "_scope", lambda req: (7, 101))
    monkeypatch.setattr(calendar_service, "callback_google", received)
    request = SimpleNamespace(session={})
    response = asyncio.run(
        settings_oauth.oauth_callback(request, "google_calendar", "fixture-state", "" if error else "fake-code", error)
    )
    assert response.headers["location"] == "/web/settings?tab=connections#conn-ws-google_calendar"
    assert response.headers["cache-control"] == "no-store"
    assert len(request.session["_flashes"]) == 1
    assert request.session["_flashes"][0]["kind"] == kind
    assert message in request.session["_flashes"][0]["text"]
    assert received.await_count == (0 if error else 1)


@pytest.mark.parametrize("outcome", ["success", "cancel", "failure", "popup"])
def test_google_settings_action_returns_to_same_dialog(outcome):
    env = environment()
    ctx = context("connections")
    popup = outcome == "popup"
    url = SETTINGS_URL.replace("http:", "https:") if popup else SETTINGS_URL
    if popup:
        ctx["request"].state = SimpleNamespace(tenant_id=7, web_user=SimpleNamespace(id=101))
    ctx["connections"].append(
        dict(
            platform="google_calendar",
            plan_allowed=True,
            purpose="Календарь",
            is_oauth=True,
            rows=[],
            manual_kinds=[],
            title="Google Календарь",
            status=None,
        )
    )
    ctx.update(
        calendar_can_create=True,
        google_calendar_oauth_configured=True,
        workspace_connection_rows=[],
        workspace_connection_write=True,
    )
    notices = {"cancel": ("info", "Вход через Google отменён."), "failure": ("error", "Авторизация не подтверждена.")}
    vendor = Path(os.environ.get("SETTINGS_TEST_VENDOR_DIR", "/nonexistent"))
    after_return = False
    seen = []

    def render(*, fragment):
        flashes = []
        if not fragment and after_return and outcome in notices:
            kind, text = notices[outcome]
            flashes.append(dict(kind=kind, text=text))
        options = {**ctx, "flashes": flashes}
        if fragment:
            verified = after_return and outcome not in notices
            if verified:
                options["calendar_connections"] = [
                    dict(id=8, provider="google_calendar", calendar_id="primary", state="verified", read_only=True)
                ]
            return env.get_template("web/_source_connect_card.html").render(
                **options,
                card=ctx["connections"][-1],
                source_connect="google_calendar",
                settings_dialog=True,
                service_state="connected" if verified else "add",
            )
        html = offline(env.get_template("web/settings.html").render(**options))
        return html.replace("http://fixture.test", "https://fixture.test") if popup else html

    def route_response(route):
        nonlocal after_return
        url = urlsplit(route.request.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path.startswith("/static/vendor/"):
            path = vendor / Path(url.path).name
            if path.is_file():
                return route.fulfill(path=path)
            return route.fulfill(
                content_type="application/javascript",
                body="window.tailwind = {};" if path.name == "tailwind.js" else "",
            )
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.path == "/web/settings":
            fragment = route.request.headers.get("x-source-connect") == "google_calendar"
            if fragment:
                assert route.request.headers.get("x-connector-surface") == "settings"
            return route.fulfill(content_type="text/html", body=render(fragment=fragment))
        if url.path == "/web/settings/calendar-connections/google/start":
            seen.append(("start", route.request.method, route.request.is_navigation_request(), url.query))
            return route.fulfill(
                content_type="text/html", body='<script>location.replace("/fixture-provider")</script>'
            )
        if url.path == "/fixture-provider":
            seen.append(("provider",))
            return route.fulfill(
                content_type="text/html",
                body='<script>location.replace("/settings/oauth/google_calendar/callback")</script>',
            )
        if url.path == "/settings/oauth/google_calendar/callback":
            seen.append(("return",))
            after_return = True
            return route.fulfill(
                content_type="text/html",
                body='<script>location.replace("/web/settings?tab=connections#conn-ws-google_calendar")</script>',
            )
        return route.fulfill(status=404)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 390, "height": 850})
        page.set_default_timeout(5000)
        page.context.route("**/*", route_response)
        page.goto(url)
        page.locator("#conn-ws-google_calendar [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        dialog.get_by_role("button", name="Подключить через Google").click()
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-connector-platform=google_calendar]")).to_be_visible()
        if outcome not in notices:
            expect(dialog.locator(".connector-summary").get_by_text("Основной календарь Google")).to_be_visible()
        else:
            expect(dialog.get_by_text(notices[outcome][1])).to_be_visible()
            expect(dialog.locator(".connector-summary").get_by_text("Основной календарь Google")).to_have_count(0)
        if popup:
            assert page.url == url
            page.keyboard.press("Escape")
            tile = page.locator("#conn-ws-google_calendar")
            expect(tile.locator(".settings-connector-pill")).to_have_text("Подключено")
            expect(tile).to_have_attribute("data-connection-action", "Проверить")
        else:
            assert page.url.startswith(SETTINGS_URL)
        assert len(page.context.pages) == 1
        assert seen == [("start", "POST", True, ""), ("provider",), ("return",)]
        browser.close()


@pytest.mark.parametrize("callback", ["cancel", "check-unverified", "check", "check-stale", "cancel-stale"])
def test_vk_settings_popup_returns_to_origination_after_authenticated_reread(callback):
    from app.api.v1.endpoints import social

    env = environment()
    ctx = context("connections")
    vk = ctx["connections"][0]
    assert vk["platform"] == "vk"
    vk.update(plan_allowed=True)
    vk["status"] = SimpleNamespace(
        state="reauth",
        label="Нужен повторный вход",
        tone="bad",
        detail="Доступ истёк.",
        can_connect=True,
        needs_action=True,
        operator_attention=False,
    )
    ctx.update(workspace_connection_write=True, workspace_connection_rows=[])
    settings_html = offline(env.get_template("web/settings.html").render(**ctx))
    after_return = False
    seen = []

    def responses(route):
        nonlocal after_return
        url = urlsplit(route.request.url)
        if url.path.startswith("/static/") and (ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=ROOT / "app" / url.path[1:])
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path == "/web/settings":
            if "x-source-connect" not in route.request.headers:
                return route.fulfill(content_type="text/html", body=settings_html)
            assert route.request.headers["x-connector-surface"] == "settings"
            seen.append(("read", after_return))
            verified = after_return and callback in {"check", "cancel-stale"}
            card = dict(vk)
            if verified:
                card["status"] = SimpleNamespace(
                    state="connected",
                    label="Подключено",
                    tone="ok",
                    detail="Доступ подтверждён.",
                    can_connect=True,
                )
            fragment = env.get_template("web/_source_connect_card.html").render(
                **ctx,
                source_connect="vk",
                settings_dialog=True,
                card=card,
                service_state="connected" if verified else "renew",
            )
            return route.fulfill(content_type="text/html", body=fragment)
        if url.path == "/connections/vk/authorize":
            assert route.request.headers["x-source-reconnect"] == "1"
            seen.append(("authorize",))
            return route.fulfill(
                json={"channel": "fixture-vk-settings", "authorize_url": "http://fixture.test/fixture-vk"}
            )
        if url.path == "/fixture-vk":
            return route.fulfill(content_type="text/html", body="Fictional provider")
        if url.path == "/fixture-vk-callback":
            after_return = True
            outcome = "check" if callback.startswith("check") else "cancel"
            body = social._reconnect_return("fixture-vk-settings", outcome).body
            return route.fulfill(content_type="text/html", body=body)
        return route.fulfill(status=404)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 390, "height": 850})
        page.set_default_timeout(5000)
        page.context.route("**/*", responses)
        page.goto(SETTINGS_URL)
        opener = page.locator("#conn-ws-vk [data-source-connect]")
        opener.click()
        dialog = page.locator("#source-connect-dialog")
        action = dialog.locator("[data-vk-connect]")
        expect(action).to_be_visible()
        assert seen == [("read", False)]
        with page.context.expect_page() as opened:
            action.click()
        popup = opened.value
        popup.wait_for_url("**/fixture-vk")
        assert popup.evaluate("window.opener === null")
        if callback == "check-stale":
            page.keyboard.press("Escape")
            expect(dialog).to_be_hidden()
            opener.click()
            expect(action).to_be_visible()
        popup.evaluate("location.replace('/fixture-vk-callback')")
        if callback == "check-stale":
            page.wait_for_timeout(400)
            expect(action).to_be_visible()
            expect(dialog.locator(".connector-summary, .source-connect-success")).to_have_count(0)
            assert seen == [("read", False), ("authorize",), ("read", False)]
        elif callback == "check":
            expect(dialog.locator(".connector-summary [role=status]")).to_have_text("ВКонтакте подключён")
        else:
            expect(dialog.locator(".connector-summary, .source-connect-success")).to_have_count(0)
            expect(dialog.get_by_role("alert")).to_contain_text(
                "отменён" if callback.startswith("cancel") else "не подтверждён"
            )
        if callback != "check-stale":
            assert seen == [("read", False), ("authorize",), ("read", True)]
        if callback != "check":
            expect(action).to_be_visible()
        assert page.url == SETTINGS_URL
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        browser.close()
