"""Source service indicators and safe in-place OAuth, with synthetic accounts and provider."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.api.v1.endpoints import social
from app.integrations.catalog import WORKSPACE_PROVIDERS
from app.integrations.oauth import source_return
from app.services.social.connections import CONNECTIONS, connection_status
from app.web import connections, source_connect
from tests.unit_web.test_p22_t48_source_management import ROOT, _connection, _source, _table_context
from tests.unit_web.test_p22_t103_source_detail import render

__source_only__ = True


def card(platform, state):
    name = {"onec": "onec", "telegram": "telegram_login"}.get(platform, "_source_connect_card")
    return render(
        name,
        request=NS(headers={"X-Source-Connect": platform}),
        source_can_write=True,
        source_connect=platform,
        service_state=state,
        card=NS(
            plan_allowed=True,
            platform=platform,
            status=_connection(state="connected" if state == "connected" else "reauth", detail="VK ID 123"),
            manual_kinds=[("user_token", "VK")],
            provider_forms=WORKSPACE_PROVIDERS if platform == "email" else (),
        ),
        workspace_connection_write=True,
        rows=[],
        flashes=[],
    )


@pytest.mark.parametrize("platform", ["vk", "email", "telegram", "onec", "yandex_disk", "mailru_cloud"])
def test_one_confirmation_and_no_repeated_vk_login(platform):
    html = card(platform, "connected")
    assert html.count('class="source-connect-success"') == 1
    assert "Сервис подключён" in html and 'data-service-state="connected"' in html
    if platform == "vk":
        assert "VK ID 123" in html
        assert "authorize?" not in html and "source-vk-token" not in html and "Подключить личным" not in html
    elif platform != "telegram":
        assert "Управление подключениями" in html and "<form" in html


def test_personal_workspace_state_requires_active_verified_rows():
    state = source_connect.workspace_state
    verified = {"state": "verified", "is_active": True, "provider_id": "gmail"}
    assert state("email", [verified], True) == "connected"
    assert state("email", [verified, dict(verified, state="unverified")], True) == "saved"
    assert state("email", [verified, dict(verified, state="reauth")], True) == "renew"
    assert state("email", [dict(verified, state="reauth")], False) == "unavailable"
    assert state("email", [dict(verified, is_active=False)], True) == "add"
    assert state("onec", [verified], True) == "add"
    assert "source-connect-success" not in card("vk", "saved")


async def test_vk_manual_key_does_not_claim_a_verified_provider_login(monkeypatch):
    row = NS(meta={}, expires_at=None)
    metadata = AsyncMock(return_value=row)
    monkeypatch.setattr("app.models.managers.user_credential_manager.user_credentials.newest_status_metadata", metadata)
    assert source_connect.vk_state(await connection_status("vk", 9)) == "saved"
    metadata.assert_awaited_once_with(user_id=9, platform="vk", kind="user_token")
    row.meta = {"user_id": 123, "refresh_available": False}
    assert source_connect.vk_state(await connection_status("vk", 9)) == "connected"
    assert source_connect.vk_state(_connection(state="renewal_unverified", needs_action=False)) == "connected"
    assert source_connect.vk_state(_connection(state="renewable", needs_action=False)) == "connected"
    assert source_connect.vk_state(_connection(state="renewal_unverified", needs_action=True)) == "renew"
    assert source_connect.vk_state(_connection(state="reauth", needs_action=True)) == "renew"
    assert source_connect.vk_state(_connection(can_connect=False)) == "unavailable"


async def test_grant_must_match_the_current_personal_telegram_revision(monkeypatch):
    grant = {"authorization_id": 8, "authorization_revision": 1, "is_active": True}
    grants = AsyncMock(return_value=[grant])
    monkeypatch.setattr(source_connect.connector_authorizations, "list_grants", grants)
    accounts = [{"authorization_id": 8, "revision": 2}]
    scope = {"tenant_id": 7, "actor_id": 9}
    assert await source_connect.telegram_state(accounts, True, **scope) == "add"
    grants.assert_awaited_once_with(**scope)
    grant["authorization_revision"] = 2
    assert await source_connect.telegram_state(accounts, True, **scope) == "connected"
    grant["is_active"] = False
    assert await source_connect.telegram_state(accounts, False, **scope) == "unavailable"


async def test_vk_personal_launch_reuses_single_use_browser_channel(monkeypatch):
    request = NS(
        headers={"X-Source-Reconnect": "1"},
        session={"token": "signed", "app_tenant_id": 7},
        state=NS(tenant_id=7, web_user=NS(id=9)),
    )
    provider = AsyncMock(return_value="https://id.vk.invalid/authorize?state=opaque")
    monkeypatch.setattr("app.services.social.vk_oauth.build_authorize_url", provider)
    start = await connections.connection_authorize(request, "vk", next="/web/sources#connect-vk")
    provider.assert_awaited_once_with(7, user_id=9)
    assert start.status_code == 200
    channel = json.loads(start.body)["channel"]
    assert not source_return.consume_vk_reconnect(request, "other")
    assert source_return.consume_vk_reconnect(request, "opaque") == channel
    assert not source_return.consume_vk_reconnect(request, "opaque")


@pytest.mark.parametrize("width,reduced", [(1440, False), (390, True)])
def test_renew_opens_directly_then_checks_again_in_the_same_dialog(width, reduced):
    home = "https://app.invalid/web/sources?filter=mine"
    provider = "https://id.vk.invalid/authorize"
    html = render(
        "sources",
        **_table_context(
            connectors=CONNECTIONS,
            connector_states={"vk": "renew"},
            sources=[_source(1, "Мой"), _source(2, "Коллеги")],
            source_connections={1: _connection(viewer_owned=True), 2: _connection(viewer_owned=False)},
        ),
    )
    checks = []

    def respond(route):
        url = route.request.url
        path = urlsplit(url).path
        if url == home:
            route.fulfill(content_type="text/html", body=html)
        elif path == "/connections/vk/authorize":
            assert route.request.headers["x-source-reconnect"] == "1"
            route.fulfill(json={"channel": "personal-vk", "authorize_url": provider})
        elif url == provider:
            route.fulfill(content_type="text/html", body="VK ID")
        elif path == "/callback":
            route.fulfill(content_type="text/html", body=social._reconnect_return("personal-vk", outcome).body)
        elif path == "/web/settings":
            assert route.request.headers["x-source-connect"] == "vk"
            checks.append(outcome)
            route.fulfill(content_type="text/html", body=card("vk", "connected" if len(checks) == 3 else "renew"))
        elif path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            route.fulfill(path=ROOT / "app" / path[1:])
        else:
            route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.context.route("**/*", respond)
        page.goto(home)
        if reduced:
            page.emulate_media(reduced_motion="reduce")
            page.evaluate("document.documentElement.classList.add('dark')")
            page.locator(".source-connect-trigger").click()
        launcher = page.locator('.source-services [data-source-connect="vk"]:visible')
        dialog = page.locator("#source-connect-dialog")
        for index, outcome in enumerate(("cancel", "check", "check")):
            with page.context.expect_page() as opened:
                (dialog.locator("[data-vk-connect]") if checks else launcher).press("Enter")
            popup = opened.value
            popup.wait_for_url(provider)
            assert popup.evaluate("window.opener === null")
            popup.evaluate("location.href = 'https://app.invalid/callback'")
            if outcome == "cancel":
                expect(dialog.get_by_role("alert")).to_contain_text("отменён")
            elif index == 1:
                expect(dialog.get_by_role("alert")).to_contain_text("не подтверждён")
        expect(dialog.locator(".source-connect-success")).to_be_visible()
        expect(dialog.locator("form")).to_have_count(0)
        expect(page.locator('[data-source-id="1"] .source-access-dot--ok')).to_have_count(1)
        expect(page.locator('[data-source-id="2"] .source-access-dot--bad')).to_have_count(1)
        assert page.url == home and checks == ["cancel", "check", "check"]
        if reduced:
            assert dialog.locator(".source-connect-success svg").evaluate("el => !el.getAnimations().length")
        page.keyboard.press("Escape")
        expect(launcher.locator('[data-service-state="connected"]')).to_be_visible()
        expect(launcher).to_be_focused()
        browser.close()
