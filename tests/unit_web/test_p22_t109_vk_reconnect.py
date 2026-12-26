"""Source VK reconnect, with isolated provider, vault and source storage."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.api.v1.endpoints import social
from app.integrations.oauth import source_return
from app.models.collection.source import Source
from app.models.managers.tenant_manager import tenant_users
from app.models.managers.user_credential_manager import user_credentials
from app.web import connections
from tests.unit_web.test_p22_t48_source_management import ROOT, _connection, _source, _table_context
from tests.unit_web.test_p22_t103_source_detail import render

__source_only__ = True

SOURCE = "/web/sources/7"
URL = "https://id.vk.invalid/authorize?state=opaque-state"


@pytest.fixture
def launch(monkeypatch):
    request = NS(
        headers={"X-Source-Reconnect": "1"},
        session={"token": "signed-login", "app_tenant_id": 7},
        state=NS(
            tenant_id=7,
            web_user=NS(id=1),
            web_perms=NS(can=Mock(return_value=True)),
            tenant=NS(id=7, plan="pro", plan_expires_at=None, is_active=True),
        ),
    )
    source = _source(7, "Стена", owner_user_id=1)
    query = Mock()
    query.return_value.select_related.return_value.first = AsyncMock(return_value=source)
    monkeypatch.setattr(Source.objects, "filter", query)
    members = AsyncMock(return_value=[NS(user_id=1), NS(user_id=2)])
    monkeypatch.setattr(tenant_users, "web_memberships_for_tenant", members)
    token = NS(meta={}, expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc))
    vault = AsyncMock(return_value=token)
    monkeypatch.setattr(user_credentials, "newest_status_metadata", vault)
    start = AsyncMock(return_value=URL)
    monkeypatch.setattr("app.services.social.vk_oauth.build_authorize_url", start)
    complete = AsyncMock(return_value={"access_token": "never-render"})
    monkeypatch.setattr(social, "complete_authorization", complete)
    return NS(**locals())


@pytest.mark.parametrize(
    "reason", ["permission", "workspace", "other", "none", "stale", "push", "platform", "ok", "plan"]
)
async def test_saved_source_must_need_the_viewers_own_vk_token(launch, reason):
    if reason == "permission":
        launch.request.state.web_perms.can.return_value = False
    elif reason == "workspace":
        launch.source.tenant_id = 8
    elif reason == "other":
        launch.source.params["token_owner"] = 2
    elif reason == "none":
        launch.source.owner_user_id = None
    elif reason == "stale":
        launch.source.params["token_owner"] = 3
    elif reason == "push":
        launch.source.params["mode"] = "push"
    elif reason == "platform":
        launch.source.platform.platform_type.db_value = "telegram"
    elif reason == "ok":
        launch.token.expires_at = None
    elif reason == "plan":
        launch.request.state.tenant.plan = "starter"
    result = await connections.connection_authorize(launch.request, "vk", next=SOURCE)
    assert result.status_code == 403
    launch.start.assert_not_awaited()
    if reason == "permission":
        launch.query.assert_not_called()
    if reason not in {"ok", "plan"}:
        launch.vault.assert_not_awaited()


async def test_expired_token_allows_manual_login_even_if_refresh_might_work(launch):
    launch.token.meta["refresh_available"] = True
    start = await connections.connection_authorize(launch.request, "vk", next=SOURCE)
    assert start.status_code == 200
    launch.start.assert_awaited_once_with(7, user_id=1)
    status = _connection(state="renewal_unverified", needs_action=False)
    owner_html = render(owner_connection=status, source_owner_id=1)
    assert "Войти в VK заново" not in owner_html
    assert "срок истёк" not in owner_html.lower()
    assert "Личное подключение" not in owner_html
    assert 'data-connection-state="renewal_unverified" hidden' in owner_html
    assert "data-vk-reconnect" not in render(owner_connection=status, source_owner_id=2)
    # Reauthorization button appears only when renewal actually failed or refresh ended.
    reauth = _connection(state="reauth", needs_action=True)
    assert "Войти в VK заново" in render(owner_connection=reauth, source_owner_id=1)


@pytest.mark.parametrize("outcome", ["check", "cancel", "error"])
async def test_only_the_matching_popup_returns_without_settings_or_credentials(launch, outcome):
    start = await connections.connection_authorize(launch.request, "vk", next=SOURCE)
    assert start.status_code == 200 and start.headers["cache-control"] == "no-store"
    payload = json.loads(start.body)
    assert payload["authorize_url"] == URL
    launch.request.state.web_perms.can.assert_called_once_with("source", "view")
    launch.query.assert_called_once_with(id=7, tenant_id=7)
    launch.members.assert_awaited_once_with(7)
    launch.vault.assert_awaited_once_with(user_id=1, platform="vk", kind="user_token")
    launch.start.assert_awaited_once_with(7, user_id=1)
    assert "opaque-state" not in str(launch.request.session)
    assert not source_return.consume_vk_reconnect(launch.request, "wrong-state")

    if outcome == "error":
        launch.complete.side_effect = RuntimeError("never-render")
    result = await social.vk_callback(
        request=launch.request,
        code="private-code",
        state="opaque-state",
        error="access_denied" if outcome == "cancel" else None,
    )
    if outcome == "cancel":
        launch.complete.assert_not_awaited()
    else:
        launch.complete.assert_awaited_once_with("private-code", "opaque-state", device_id=None)
    html = result.body.decode()
    assert result.headers["referrer-policy"] == "no-referrer"
    assert f'data-channel="{payload["channel"]}"' in html and f'data-result="{outcome}"' in html
    assert all(text not in html for text in ("never-render", "private-code", "opaque-state", "/settings"))
    assert not source_return.consume_vk_reconnect(launch.request, "opaque-state")


@pytest.mark.parametrize("change", ["workspace", "session", "expiry"])
def test_stale_or_foreign_session_cannot_notify_source(launch, change, monkeypatch):
    assert source_return.remember_vk_reconnect(launch.request, URL)
    if change == "expiry":
        monkeypatch.setattr(source_return, "time", NS(time=lambda: 10**11))
    elif change == "workspace":
        launch.request.session["app_tenant_id"] = 8
    else:
        launch.request.session["token"] = "another-login"
    assert not source_return.consume_vk_reconnect(launch.request, "opaque-state")


@pytest.mark.parametrize("owner", [None, 2])
def test_no_reconnect_for_an_unowned_or_other_members_token(owner):
    html = render(owner_connection=_connection(), source_owner_id=owner)
    assert "data-vk-reconnect" not in html
    if owner:
        assert "попросите владельца" in html


@pytest.mark.parametrize("dialog,width,dark", [(False, 1440, False), (True, 390, True)])
def test_return_preserves_edits_and_requires_authenticated_confirmation(dialog, width, dark):
    def detail(fragment, connected=False):
        status = _connection()
        if connected:
            status = _connection(state="connected", label="Подключено", detail="VK ID", tone="ok", needs_action=False)
        return render(
            "_source_detail_body" if fragment else "source_detail",
            dialog_view=fragment,
            pending_count=4,
            given_up=1,
            owner_connection=status,
            source_owner_id=1,
            is_ready=connected,
            readiness_hint="" if connected else "Нужно войти заново",
        )

    html = detail(False)
    if dialog:
        html = render("sources", **_table_context(sources=[_source(7, "Стена")], source_connections={7: _connection()}))
    home = "https://app.invalid" + ("/web/sources" if dialog else SOURCE)
    launches, checks = [], []

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path
        if request.url == home:
            route.fulfill(content_type="text/html", body=html)
        elif path == "/connections/vk/authorize":
            assert request.headers.get("x-source-reconnect") == "1"
            launches.append(request.url)
            route.fulfill(json={"channel": "source-popup", "authorize_url": URL})
        elif request.url == URL:
            route.fulfill(content_type="text/html", body="VK ID")
        elif path == "/callback":
            route.fulfill(content_type="text/html", body=social._reconnect_return("source-popup", outcome).body)
        elif path == SOURCE + "/dialog":
            if launches:
                checks.append(outcome)
            route.fulfill(content_type="text/html", body=detail(True, connected=len(checks) == 2))
        elif path.startswith("/static/") and (ROOT / "app" / path[1:]).is_file():
            route.fulfill(path=ROOT / "app" / path[1:])
        else:
            route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.context.route("**/*", respond)
        page.goto(home)
        page.evaluate("dark => document.documentElement.classList.toggle('dark', dark)", dark)
        if dialog:
            page.locator('[data-source-filter="attention"]').click()
            page.locator("[data-source-search]").fill("Стена")
            page.locator(".sources-table-name").click()
        before_login = page.url
        name = page.locator("#source-name")
        name.fill("Черновик")
        for metric in ("waiting", "stopped"):
            page.locator(f'[aria-controls="source-{metric}"]').press("Enter")
            expect(page.locator(f"#source-{metric}")).to_be_visible()
            expect(page.locator(".source-breakdown:visible")).to_have_count(1)
        link = page.locator("[data-vk-reconnect]")
        for outcome, text in (
            ("cancel", "отменён"),
            ("error", "Не удалось"),
            ("check", "Не удалось"),
            ("check", "подтверждено"),
        ):
            with page.context.expect_page() as opened:
                link.press("Enter")
            popup = opened.value
            popup.wait_for_url(URL)
            assert popup.evaluate("window.opener === null")
            popup.evaluate("location.href = 'https://app.invalid/callback'")
            expect(page.locator("[data-vk-result]")).to_contain_text(text)
            expect(name).to_have_value("Черновик")
            assert page.url == before_login
            if dialog:
                expect(page.locator("#source-detail-dialog")).to_have_attribute("open", "")
                expect(page.locator("[data-source-search]")).to_have_value("Стена")
                expect(page.locator('[data-source-filter="attention"]')).to_have_attribute("aria-pressed", "true")
        assert len(launches) == 4 and checks == ["check", "check"]
        expect(link).to_have_count(0)
        expect(page.locator(".source-note")).to_have_count(0)
        expect(page.locator("[data-source-connection]")).to_contain_text("Подключено")
        browser.close()
