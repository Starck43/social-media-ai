"""Settings requests with actor-bound synthetic reads, using the real catalog and templates."""

import asyncio
import os
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from starlette.requests import Request
from starlette.responses import HTMLResponse

from app.web import settings as web
from tests.shared.settings_layout_fixtures import ROOT, context, environment

__source_only__ = True

OAUTH = {"gmail", "yandex_mail", "mailru_mail", "vk", "google_calendar", "yandex_calendar", "slack", "yandex_disk"}


@pytest.fixture
def settings_request(monkeypatch):
    from app.admin import csrf
    from app.core.config import settings
    from app.integrations.email import gmail_connection
    from app.models.managers.user_credential_manager import user_credentials
    from app.models.managers.workspace_connection_manager import workspace_connections
    from app.services.connections import provider_oauth
    from app.services.file_workspace import yandex_oauth
    from app.services.social import connections
    from app.web import settings_connections, source_connect

    # Readiness scenarios use an explicitly open service catalog.
    monkeypatch.setattr(web, "hidden_for_user", AsyncMock(return_value=frozenset()))
    rows = AsyncMock()
    vault = AsyncMock(return_value=[])
    statuses = AsyncMock()
    monkeypatch.setattr(workspace_connections, "list_for_actor", rows)
    monkeypatch.setattr(user_credentials, "web_metadata_for_user", vault)
    monkeypatch.setattr(connections, "connection_statuses", statuses)
    monkeypatch.setattr(
        settings_connections,
        "load_calendar_connections_view",
        AsyncMock(return_value=dict(items=[], selected_connection_id=None, choice_required=False)),
    )
    monkeypatch.setattr(settings_connections, "load_slack_connections_view", AsyncMock(return_value=[]))
    monkeypatch.setattr(web, "_yandex_browse_csrf", lambda request: "fixture")
    monkeypatch.setattr(csrf, "issue_token", lambda request: "fixture")
    monkeypatch.setattr(yandex_oauth, "write_configured", lambda: False)
    env = environment()

    def render(request, template, **ctx):
        return HTMLResponse(env.get_template(template).render(**dict(context("connections"), **ctx)))

    monkeypatch.setattr(web, "render", render)

    def fetch(key=None, *, superuser=False, writable=True, ready=(), active=None, surface="settings", expected=200):
        monkeypatch.setattr(settings, "VK_APP_ID", "fixture" if "vk" in ready else None)
        monkeypatch.setattr(gmail_connection, "gmail_configured", lambda: "gmail" in ready)
        monkeypatch.setattr(source_connect, "google_calendar_oauth_configured", lambda: "google_calendar" in ready)
        monkeypatch.setattr(yandex_oauth, "oauth_configured", lambda: "yandex_disk" in ready)
        for provider in ("yandex_mail", "mailru_mail", "yandex_calendar", "slack"):
            monkeypatch.setattr(provider_oauth, provider + "_oauth_configured", lambda p=provider: p in ready)
        statuses.return_value = [
            connections.ConnectionStatus("vk", "connected" if active == "vk" else "missing", "VK", "", False, True)
        ]
        saved = []
        if active:
            saved.append(
                dict(
                    id=17,
                    provider_id="gmail_api" if active == "gmail" else active,
                    auth_method="oauth2_metadata" if active == "gmail" else "app_password",
                    account_login="sample@example.test",
                    state="reauth",
                    state_label="Повторный вход",
                    is_active=True,
                    label="Sample",
                    checked_at=None,
                    check_detail="",
                )
            )
        rows.return_value = saved, writable
        headers = [(b"x-source-connect", key.encode()), (b"x-connector-surface", surface.encode())] if key else []
        request = Request(
            dict(
                type="http",
                app=NS(state=NS()),
                path="/web/settings",
                query_string=b"tab=connections",
                headers=headers,
                session={},
            )
        )
        request.state.web_user = NS(id=11, username="Test", is_active=True, is_superuser=superuser)
        request.state.tenant = NS(id=7, is_active=True)
        request.state.tenant_id = 7
        request.state.memberships = [NS(channel="web", is_active=True, tenant_id=7, user_id=11)]
        request.state.web_perms = NS(
            can_manage_workspace=lambda tid: True, is_superuser_role=True, can=lambda *_: writable
        )
        before = rows.await_count, vault.await_count, statuses.await_count
        result = asyncio.run(web.settings_page(request))
        if key in web.hidden_for_user.return_value:
            assert (rows.await_count, vault.await_count, statuses.await_count) == before
            assert result.status_code == expected == 404
            return BeautifulSoup(result.body, "html.parser")
        rows.assert_awaited_with(
            tenant_id=7,
            actor_id=11,
            **({"include_yandex_folder": True} if key == "yandex_disk" and surface == "settings" else {}),
        )
        vault.assert_awaited_with(user_id=11)
        statuses.assert_awaited_with(11)
        assert result.status_code == expected
        return BeautifulSoup(result.body, "html.parser")

    return fetch


@pytest.mark.parametrize("superuser", [False, True])
def test_unconfigured_services_have_no_launchers_or_dialogs(settings_request, superuser):
    doc = settings_request(superuser=superuser)
    for key in sorted(OAUTH):
        card = doc.select_one(f"#conn-ws-{key}")
        if superuser:
            assert card.select_one(".settings-connector-pill").get_text(strip=True) == "Не настроено"
            assert not card.select("button, a, form, [data-source-connect], .settings-connector-chevron")
            assert not card.has_attr("data-connection-action") and not card.has_attr("data-connector-attention")
        else:
            assert card is None
        settings_request(key, superuser=superuser, expected=404)
        settings_request(key, superuser=superuser, surface="sources", expected=404)
    for key in ("custom_mail", "mailru_cloud", "max", "onec", "local_gateway", "telegram"):
        assert doc.select_one(f'#conn-ws-{key} [data-source-connect="{key}"]')
    mail = settings_request("email", superuser=superuser, active="yandex_mail")
    assert [item["value"] for item in mail.select("[name=provider_id]")] == ["custom_mail"]
    assert not mail.select("[data-workspace-connection], [action*=oauth]")


def test_hidden_google_services_cannot_be_restored_by_readiness_or_saved_grants(settings_request, monkeypatch):
    policy = AsyncMock(return_value=frozenset({"gmail", "gmail_api", "google_calendar"}))
    monkeypatch.setattr(web, "hidden_for_user", policy)
    doc = settings_request(ready=OAUTH, active="gmail")
    assert not doc.select("#conn-ws-gmail, #conn-ws-google_calendar, [data-source-connect=gmail]")
    assert doc.select_one("#conn-ws-yandex_calendar") and doc.select_one("#conn-ws-yandex_mail")
    for key in ("gmail", "google_calendar"):
        settings_request(key, ready=OAUTH, active=key, expected=404)
    policy.return_value = frozenset()
    assert settings_request(ready=OAUTH).select_one("#conn-ws-gmail")


def test_configured_services_visible_without_create_rights(settings_request):
    doc = settings_request(writable=False, ready=OAUTH)
    assert all(p.get_text(strip=True) != "Не настроено" for p in doc.select(".settings-connector-pill"))
    for key in OAUTH:
        assert doc.select_one(f"#conn-ws-{key} [data-source-connect]")
    assert not settings_request("yandex_mail", writable=False, ready=OAUTH).select("form")


@pytest.mark.parametrize("key", ["yandex_calendar", "google_calendar"])
def test_calendar_uses_own_client(settings_request, key):
    doc = settings_request(key, ready={key})
    assert doc.section["data-service-state"] == "add"
    assert doc.select_one('form[action*="/calendar-connections/"][action$="/start"]')
    assert not doc.select('input[type="password"]')


@pytest.mark.parametrize("key", sorted(OAUTH))
def test_saved_accounts_keep_disconnect_without_setup_or_renewal(settings_request, key):
    card = settings_request(active=key).select_one(f"#conn-ws-{key}")
    assert card.select_one("[data-source-connect]") and "Не настроено" not in card.get_text()
    assert not card.has_attr("data-connection-action") and not card.has_attr("data-connector-attention")
    dialog = settings_request(key, active=key)
    assert dialog.section["data-service-state"] == "unavailable"
    assert dialog.select_one('form[action$="/disconnect"], form[action$="/disable"]')
    assert not dialog.select(
        'form[action$="/start"], form[action$="/connect"], form[action$="/enable"], input[type="password"], [data-vk-connect], [data-calendar-renew]'
    )
    settings_request(key, surface="sources", active=key, expected=404)


def test_connector_visibility_in_browser(settings_request):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    pages = {str(admin): str(settings_request(superuser=admin)) for admin in (True, False)}

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname == "fixture.test":
            if url.path == "/web/settings":
                return route.fulfill(content_type="text/html", body=pages[url.query])
            if url.path.startswith("/static/") and (asset := ROOT / "app" / url.path[1:]).is_file():
                return route.fulfill(path=asset)
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.environ.get("CHROMIUM_BIN"))
        page = browser.new_page()
        page.route("**/*", serve)
        for width, theme in ((390, "dark"), (1360, "light")):
            page.set_viewport_size({"width": width, "height": 850})
            page.emulate_media(color_scheme=theme)
            for admin in (True, False):
                page.goto(f"http://fixture.test/web/settings?{admin}")
                card = page.locator("#conn-ws-yandex_calendar")
                if admin:
                    expect(card.get_by_text("Не настроено", exact=True)).to_be_visible()
                    expect(card.locator("a,button,form,[tabindex]")).to_have_count(0)
                    assert card.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
                else:
                    expect(card).to_have_count(0)
                expect(page.locator("#conn-ws-custom_mail button[data-source-connect]")).to_be_visible()
        browser.close()


@pytest.mark.parametrize("picker_id", ["new", 12])
@pytest.mark.parametrize("ready", [False, True])
def test_task_folder_launchers(picker_id, ready):
    html = (
        environment()
        .get_template("web/_task_folder_panel.html")
        .render(
            values={"task_type": "documents"},
            automation={},
            picker_id=picker_id,
            task=None if picker_id == "new" else {"id": picker_id},
            unconfigured_connectors=[] if ready else ["yandex_disk"],
        )
    )
    dom = BeautifulSoup(html, "html.parser")
    assert bool(dom.select_one('[data-source-connect="yandex_disk"]')) == ready
    assert dom.select_one('[data-source-connect="mailru_cloud"]')
