"""VK access across Settings and Sources, with an offline browser and a synthetic vault boundary."""

import os
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from app.admin.csrf import CSRFTokenManager, issue_token
from app.models.managers.user_credential_manager import user_credentials
from app.web.connections import connection_disconnect
from tests.shared.settings_layout_fixtures import environment
from tests.unit_web.test_connection_settings_attention import URL, browser_routes, settings_context

__source_only__ = True


@pytest.mark.parametrize("settings", [True, False])
@pytest.mark.parametrize(
    ("state", "step"),
    [
        ("missing", "add"),
        ("connected", "saved"),
        ("connected", "connected"),
        ("renewal_unverified", "saved"),
        ("reauth", "renew"),
        ("unconfigured", "unavailable"),
    ],
)
def test_vk_login_is_oauth_only_and_personal_disconnect_is_visible_in_settings(settings, state, step):
    ctx = settings_context()
    card = ctx["connections"][0]
    card["status"].state = state
    card["status"].can_connect = state != "unconfigured"
    card["vk_disconnect_csrf"] = "fixture-vk-session"
    linked = state not in {"missing", "unconfigured"}
    if linked:
        card["rows"] = [
            NS(id=14, kind="user_token", label="fictional-private-label", is_active=True),
            NS(id=15, kind="oauth_pending", label="fictional-state", is_active=True),
        ]
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card=card,
            source_connect="vk",
            settings_dialog=settings,
            service_state=step,
            vk_history_workspace=7,
            vk_history_active=linked,
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert not doc.select('input[type="password"], input[name="secret"], form[action="/web/settings/credentials"]')
    assert "vk::user_token" not in html and "Подключить личным токеном" not in html
    assert "fictional-private-label" not in html and "fictional-state" not in html
    assert "/credentials/15/disable" not in html
    # The retry inside a template must be inert until an unconfirmed popup return.
    oauth = doc.find(attrs={"data-vk-connect": True})
    if step != "unavailable" and (settings or step != "connected") and not (settings and state == "renewal_unverified"):
        assert bool(oauth.find_parent("template", attrs={"data-vk-retry": True})) == (settings and step == "connected")
        assert oauth["href"] == "/connections/vk/authorize?next=/web/sources%23connect-vk"
    else:
        assert oauth is None
    actions = doc.select('form[action="/connections/vk/disconnect"]')
    if not (settings and linked):
        assert not actions and "/settings/vk-history/" not in html and "/credentials/14/disable" not in html
        return
    (disconnect,) = actions
    assert not disconnect.find_parent("details")
    assert disconnect["method"] == "post" and disconnect["data-confirm"]
    assert disconnect.select_one('input[name="_csrf"]')["value"] == "fixture-vk-session"
    assert disconnect.button.get_text(strip=True) == "Отключить"
    assert not doc.select('form[action^="/web/settings/credentials/"]')
    assert "Отключить личный ключ" not in html
    history = doc.select_one('form[action="/settings/vk-history/disable"][data-confirm]')
    assert history.select_one('input[name="tenant_id"][value="7"]')
    assert bool(doc.select_one('form[action="/settings/vk-history/enable"]')) == (state != "reauth")


def test_plan_denial_keeps_personal_disconnect_and_existing_history_opt_out():
    ctx = settings_context(vk_plan_allowed=False)
    card = ctx["connections"][0]
    card["status"].state = "unavailable"
    card["rows"] = [NS(id=16, kind="user_token", label="fictional-private-label", is_active=True)]
    html = (
        environment()
        .get_template("web/_source_connect_card.html")
        .render(
            **ctx,
            card=card,
            source_connect="vk",
            settings_dialog=True,
            service_state="unavailable",
            vk_history_workspace=7,
            vk_history_active=True,
        )
    )
    doc = BeautifulSoup(html, "html.parser")
    assert doc.select_one('[data-plan-gated="vk"]')
    assert not doc.select("[data-vk-connect], input[type=password]")
    assert [form["action"] for form in doc.select("form")] == [
        "/settings/vk-history/disable",
        "/connections/vk/disconnect",
    ]


@pytest.mark.parametrize(("width", "theme"), [(390, "dark"), (1440, "light")])
def test_vk_disconnect_cancel_then_accept_and_reread(width, theme):
    ctx = settings_context(write=False)
    card = ctx["connections"][0]
    card["vk_disconnect_csrf"] = "fictional-bound-token"
    posts = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"), args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.set_default_timeout(5000)
        calls = browser_routes(page, ctx)

        def disconnect(route):
            req = route.request
            headers = req.headers
            posts.append((req.method, headers["x-app-user"], headers["x-app-workspace"], parse_qs(req.post_data)))
            card["status"].state = "missing"
            page.evaluate("window.fixtureVkServerState = 'add'")
            route.fulfill(status=302, headers={"Location": "/settings?tab=connections"})

        page.route("**/connections/vk/disconnect", disconnect)
        page.goto(URL)
        page.evaluate(
            """theme => {
                window.AppTheme.setMode(theme);
                window.fixtureVkServerState = 'connected';
                window.fixtureCloudServerState = 'add';
            }""",
            theme,
        )
        page.locator("#conn-ws-vk [data-source-connect]").click()
        dialog = page.locator("#source-connect-dialog")
        action = dialog.get_by_role("button", name="Отключить", exact=True)
        expect(action).to_be_visible()
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        action.press("Enter")
        confirm = page.locator("#ui-confirm")
        expect(confirm).to_contain_text("во всех пространствах")
        confirm.locator("[data-confirm-cancel]").click()
        expect(action).to_be_focused()
        assert posts == []
        action.click()
        confirm.locator("[data-confirm-accept]").click()
        expect(dialog.locator('[data-service-state="add"]')).to_be_visible()
        expect(action).to_have_count(0)
        expect(dialog.locator("[data-vk-connect]")).to_be_visible()
        assert posts == [("POST", "101", "7", {"_csrf": ["fictional-bound-token"]})]
        assert calls == [("vk", "GET", "tab=connections")] * 2
        page.keyboard.press("Escape")
        expect(page.locator("#conn-ws-vk .settings-connector-badge-wrap")).to_contain_text("Не подключено")
        browser.close()


@pytest.mark.asyncio
async def test_vk_disconnect_rejects_changed_context_and_deletes_only_own_keys_and_pending_states(monkeypatch):
    manager = CSRFTokenManager("fixture-only")
    request = NS(
        state=NS(web_user=NS(id=101), tenant_id=7),
        headers={"X-App-User": "101", "X-App-Workspace": "7"},
        app=NS(state=NS(csrf_manager=manager)),
        session={},
        form=AsyncMock(return_value={}),
    )
    from contextlib import asynccontextmanager

    session = object()

    @asynccontextmanager
    async def lock_owner(*, user_id):
        assert user_id == 101
        yield session

    monkeypatch.setattr(user_credentials, "locked_vk_owner", lock_owner)
    read = AsyncMock(side_effect=AssertionError("Disconnect must not fetch secret-bearing rows"))
    delete = AsyncMock(return_value=2)
    monkeypatch.setattr(user_credentials, "filter", read)
    monkeypatch.setattr(user_credentials, "delete", delete)
    assert (await connection_disconnect(request, "vk")).status_code == 403
    request.form.return_value = {"_csrf": issue_token(request)}
    request.session = {}
    assert (await connection_disconnect(request, "vk")).status_code == 403
    request.form.return_value = {"_csrf": issue_token(request)}
    for header in ("X-App-Workspace", "X-App-User"):
        original = request.headers[header]
        request.headers[header] = "42"
        assert (await connection_disconnect(request, "vk")).status_code == 409
        request.headers[header] = original
    delete.assert_not_awaited()
    result = await connection_disconnect(request, "vk")
    assert result.status_code == 302 and result.headers["location"] == "/settings?tab=connections"
    read.assert_not_awaited()
    delete.assert_awaited_once_with(
        session=session, user_id=101, platform="vk", kind__in=("user_token", "oauth_pending")
    )
