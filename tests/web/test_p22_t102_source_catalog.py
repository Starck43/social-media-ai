"""Authenticated source directory and provider metadata boundary."""

import asyncio
import os
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect

from app.core.config import settings
from app.core.permissions import service_permission_scope
from app.core.tenant_context import tenant_scope
from app.models import Source
from app.services.social.base import BaseClient
from app.types import SourceType
from app.web.source_catalog import vk_identity
from tests.collection.test_web_sources import (
    _client,
    _csrf,
    _drop,
    _drop_source,
    _login,
    _name,
    _platform_id,
    _register,
)


@pytest.fixture
async def catalog_owner(monkeypatch):
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic-service-key")
    async with await _client() as client:
        user, tenant_id = await _register(client, "Catalog")
        source = None
        try:
            await _login(client, user.username)
            platform_id = await _platform_id("vk")
            with tenant_scope(tenant_id), service_permission_scope("source", "create"):
                source = await Source.objects.create(
                    tenant_id=tenant_id,
                    platform_id=platform_id,
                    name=_name("Каталог") + "x" * 115,
                    external_id="club4711",
                    source_type=SourceType.GROUP,
                    is_active=True,
                )
            yield client, source, user
        finally:
            if source:
                await _drop_source(source.id)
            await _drop(user, tenant_id)


@pytest.mark.tenancy
async def test_authenticated_check_uses_only_metadata_and_rejects_cross_workspace(catalog_owner, monkeypatch):
    client, source, _ = catalog_owner
    calls = []

    async def transport(self, method, params, **kwargs):
        calls.append((method, params.get("group_id")))
        return {"response": {"groups": [{"id": 4711, "name": "Example"}]}}

    monkeypatch.setattr(BaseClient, "_make_request", transport)
    url = f"/web/sources/{source.id}/check"
    page = await client.get("/web/sources")
    assert page.status_code == 200 and url in page.text
    assert f'href="/web/tasks/new?source_id={source.id}"' in page.text
    draft = await client.get(f"/web/tasks/new?source_id={source.id}")
    assert draft.status_code == 200 and f'name="source_ids" value="{source.id}" checked' in draft.text
    assert (await client.post(url, data={"_csrf": "invalid"})).status_code == 403
    async with await _client() as outsider:
        other, workspace = await _register(outsider, "OtherCatalog")
        try:
            await _login(outsider, other.username)
            assert source.name not in (await outsider.get("/web/sources")).text
            denied = await outsider.post(url, data={"_csrf": await _csrf(outsider, "/web/sources")})
            assert "недоступен" in denied.text and source.name not in denied.text
        finally:
            await _drop(other, workspace)
    assert not calls
    response = await client.post(url, data={"_csrf": await _csrf(client, "/web/sources")})
    assert "Страница найдена" in response.text and "synthetic" not in response.text
    assert calls == [("groups.getById", "4711")]

    async def unavailable(*args, **kwargs):
        raise TimeoutError("synthetic-secret")

    monkeypatch.setattr(BaseClient, "_make_request", unavailable)
    failure = await client.post(url, data={"_csrf": await _csrf(client, "/web/sources")})
    assert "недоступна" in failure.text and "synthetic-secret" not in failure.text
    with tenant_scope(source.tenant_id), service_permission_scope("source", "view"):
        assert (await Source.objects.get(id=source.id)).last_checked is None
    chat = await client.get("/web/chat")
    assert 'href="/web/sources#connect"' in chat.text and "Подобрать источники" in chat.text


async def test_identity_does_not_confirm_wrong_or_missing_target():
    class Provider:
        async def resolve_group(self, key):
            return {"id": -65} if key == "123" else None

    for target in ("123", "community"):
        assert "не найдена или скрыта" in await vk_identity(Provider(), "group", target)
    assert "недоступна" in await vk_identity(Provider(), "album", "42")


@pytest.mark.tenancy
async def test_authenticated_catalog_in_chromium(catalog_owner, monkeypatch):
    client, source, _ = catalog_owner

    calls = []
    release = asyncio.Event()
    sandbox_release = asyncio.Event()
    connect_release = asyncio.Event()
    check_diagnostic = "diagnostic" * 40
    mail_redirects = []

    async def transport(self, method, params, **kwargs):
        calls.append(method)
        await asyncio.wait_for(release.wait(), 4)
        return {"response": {"groups": [{"id": 4711}]}}

    monkeypatch.setattr(BaseClient, "_make_request", transport)
    monkeypatch.setattr(settings, "VK_APP_ID", "synthetic-app-id")

    # Serve local assets and authenticated requests with no external network.

    async def serve(route):
        parts = urlsplit(route.request.url)
        if parts.hostname != "testserver":
            await route.abort()
            return
        if parts.path == "/web/tasks/discovery/sandbox":
            await asyncio.wait_for(sandbox_release.wait(), 5)
        headers = {}
        if connect_header := route.request.headers.get("x-source-connect"):
            headers["X-Source-Connect"] = connect_header
            await asyncio.wait_for(connect_release.wait(), 5)
        check = parts.path == f"/web/sources/{source.id}/check"
        save_mail = parts.path == "/web/settings/workspace-connections" and connect_header == "email"
        if route.request.method == "POST" and (check or save_mail):
            headers["content-type"] = route.request.headers["content-type"]
            response = await client.post(
                route.request.url,
                content=route.request.post_data_buffer,
                headers=headers,
                follow_redirects=False,
            )
            body = response.content
            if check:
                # Keep the real message while stressing the row with a long unbroken result.
                body += b" " + check_diagnostic.encode()
            if save_mail:
                mail_redirects.append(response.status_code)
                # Playwright only routes the first request of a navigation redirect.
                # Follow the actual authenticated Location in the ASGI transport.
                response = await client.get(response.headers["location"], headers={"X-Source-Connect": connect_header})
                body = response.content
        elif route.request.method == "GET":
            response = await client.get(route.request.url, headers=headers)
            body = response.content
        else:
            await route.abort()
            return
        await route.fulfill(
            status=response.status_code,
            content_type=response.headers.get("content-type", "text/plain"),
            body=body,
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            page.set_default_timeout(5000)
            await page.route("**/*", serve)
            catalog_url = "http://testserver/web/sources"
            settings_url = "http://testserver/web/settings?tab=connections"
            await page.goto(settings_url)
            dialog = page.locator("#source-connect-dialog")
            content = page.locator("#source-connect-dialog[open] [data-connect-content]")
            vk = content.locator('[data-connector-platform="vk"]')

            async def open_vk(*, check_loading=False):
                vk_card = page.locator("#conn-ws-vk")
                await vk_card.locator("[data-connector-toggle]").click()
                launcher = vk_card.locator('[data-source-connect="vk"]')
                await launcher.press("Enter")
                await expect(dialog.get_by_role("heading", name="ВКонтакте", exact=True)).to_be_visible()
                if check_loading:
                    progress = dialog.locator("[data-connect-progress]")
                    await expect(progress).to_be_visible()
                    assert await dialog.evaluate(
                        """el => el.getAnimations({subtree: true})
                        .every(animation => Number(animation.effect.getComputedTiming().duration) <= 50)"""
                    )
                    connect_release.set()
                    await expect(progress).to_be_hidden()
                await expect(vk.locator('a[href^="/connections/vk/authorize?"]')).to_be_visible()
                await expect(vk.locator('form[action="/web/settings/credentials"]')).to_have_count(1)
                assert await dialog.evaluate("el => el.contains(document.activeElement)")
                await page.keyboard.press("Tab")
                assert await dialog.evaluate("el => el.contains(document.activeElement)")
                await expect(page).to_have_url(settings_url)
                await page.keyboard.press("Escape")
                await expect(dialog).to_be_hidden()
                await expect(launcher).to_be_focused()

            await page.emulate_media(reduced_motion="reduce")
            await open_vk(check_loading=True)
            await page.emulate_media(reduced_motion="no-preference")

            email_card = page.locator("#conn-ws-email")
            await email_card.locator("[data-connector-toggle]").click()
            email_launcher = email_card.locator('[data-source-connect="email"]')
            await expect(email_launcher).to_be_visible()
            await email_launcher.click()
            email = content.locator('[data-connector-platform="email"]')
            mailru = email.locator('[data-provider="mailru_mail"]')
            await mailru.locator("summary").click()
            mail_form = mailru.locator('form[action="/web/settings/workspace-connections"]')
            await expect(mail_form.locator('input[type="password"]')).to_be_visible()
            await expect(mail_form.locator('input[name="_csrf"]')).not_to_have_value("")
            await expect(mail_form.locator('input[name="provider_id"]')).to_have_value("mailru_mail")
            await mail_form.locator('input[name="account_login"]').fill("invalid@example.invalid")
            await mail_form.locator('input[name="app_password"]').fill("   ")
            await mail_form.get_by_role("button", name="Сохранить подключение").click()
            await expect(email.get_by_text("Проверьте поля формы.", exact=False)).to_be_visible()
            await expect(email.locator("[data-workspace-connection]")).to_have_count(0)
            assert mail_redirects == [303]
            await mailru.locator("summary").click()
            await mail_form.locator('input[name="account_login"]').fill("valid@example.invalid")
            await mail_form.locator('input[name="app_password"]').fill("synthetic-test-only")
            await mail_form.get_by_role("button", name="Сохранить подключение").click()
            await expect(email.locator("[data-workspace-connection]")).to_contain_text("valid@example.invalid")
            await expect(email.locator(".sources-dialog-flash--success")).to_contain_text("Доступ ещё не проверен")
            assert mail_redirects == [303, 303]
            assert "synthetic-test-only" not in await email.inner_html()
            await expect(email.locator(".source-connect-success")).to_have_count(0)
            await expect(page).to_have_url(settings_url)
            await page.keyboard.press("Escape")
            await expect(dialog).to_be_hidden()
            await expect(email_launcher).to_be_focused()

            cards = await browser.new_page()
            await cards.route("**/*", serve)
            service_forms = (
                ("telegram", "/web/settings/telegram-accounts/workspace/login", "phone"),
                ("onec", "/web/settings/onec/connect", "base_url"),
                ("yandex_disk", "/web/settings/yandex-connections", "oauth_token"),
                ("mailru_cloud", "/web/settings/mailru-cloud-connections/start?from_sources=1", "account"),
            )
            for platform, action, field in service_forms:
                await cards.set_extra_http_headers({"X-Source-Connect": platform})
                await cards.goto(settings_url)
                step = cards.locator(f'[data-connector-platform="{platform}"]')
                form = step.locator(f'form[action="{action}"]')
                await expect(form.locator(f'input[name="{field}"]')).to_be_visible()
                await expect(form.locator('input[name="_csrf"]')).not_to_have_value("")
                await expect(page).to_have_url(settings_url)
                await expect(dialog).to_be_hidden()
            await cards.close()

            await page.goto(catalog_url)
            await expect(page.locator("[data-sources-connect-panel]")).to_have_count(0)
            sandbox = page.locator("[data-source-sandbox]")
            await expect(sandbox.locator("[data-source-connect]")).to_have_count(0)
            await sandbox.locator("[data-unified-task-editor]").click()
            sandbox_dialog = page.locator("[data-unified-editor-dialog]")
            await sandbox_dialog.wait_for(state="visible")
            await expect(dialog).to_be_hidden()
            sandbox_loader = sandbox_dialog.locator("[data-dialog-loader]")
            await sandbox_loader.wait_for(state="visible")
            sandbox_geometry = await sandbox_dialog.evaluate(
                """el => {
                    const rect = el.getBoundingClientRect();
                    const style = getComputedStyle(el);
                    const loader = el.querySelector("[data-dialog-loader]");
                    const frame = el.querySelector("iframe");
                    const loaderRect = loader.getBoundingClientRect();
                    const frameRect = frame.getBoundingClientRect();
                    return {
                        cx: rect.left + rect.width / 2,
                        cy: rect.top + rect.height / 2,
                        height: rect.height,
                        border: [style.borderTopWidth, style.borderRightWidth,
                            style.borderBottomWidth, style.borderLeftWidth].join(" "),
                        loaderOverFrame: loaderRect.top === frameRect.top
                            && loaderRect.height === frameRect.height,
                    };
                }"""
            )
            assert abs(sandbox_geometry["cx"] - 640) < 2
            assert abs(sandbox_geometry["cy"] - 400) < 2
            assert sandbox_geometry["border"] == "1px 1px 1px 1px"
            assert sandbox_geometry["loaderOverFrame"] is True
            sandbox_release.set()
            sandbox_frame = page.frame_locator("[data-unified-editor-dialog] iframe")
            await sandbox_frame.locator("[data-vk-sandbox]").wait_for()
            await sandbox_loader.wait_for(state="hidden")
            sandbox_panel_style = await sandbox_frame.locator("[data-vk-sandbox]").evaluate(
                """el => {
                    const style = getComputedStyle(el);
                    return {
                        border: [style.borderTopWidth, style.borderRightWidth,
                            style.borderBottomWidth, style.borderLeftWidth].join(" "),
                        background: style.backgroundColor,
                    };
                }"""
            )
            assert sandbox_panel_style["border"] == "0px 0px 0px 0px"
            assert sandbox_panel_style["background"] == "rgba(0, 0, 0, 0)"
            loaded_geometry = await sandbox_dialog.evaluate(
                """el => {
                    const rect = el.getBoundingClientRect();
                    const header = el.querySelector("header").getBoundingClientRect();
                    const frame = el.querySelector("iframe").getBoundingClientRect();
                    return {
                        height: rect.height,
                        cx: rect.left + rect.width / 2,
                        cy: rect.top + rect.height / 2,
                        fits: rect.height <= 800 - 32 + 1,
                        frameFitsHeader: Math.abs(rect.height - header.height - frame.height) <= 2,
                    };
                }"""
            )
            assert loaded_geometry["height"] > sandbox_geometry["height"]
            assert loaded_geometry["fits"] is True
            assert loaded_geometry["frameFitsHeader"] is True
            assert abs(loaded_geometry["cx"] - 640) < 2
            assert abs(loaded_geometry["cy"] - 400) < 2
            assert "embedded=1" in (await sandbox_dialog.locator("iframe").get_attribute("src"))
            assert "← К задачам" not in await sandbox_frame.locator("body").inner_text()
            await sandbox_dialog.locator('header form[method="dialog"] button').click()
            await sandbox_dialog.wait_for(state="hidden")
            await expect(page).to_have_url(catalog_url)
            search = page.locator("[data-source-search]")
            search_box = await search.bounding_box()
            filter_box = await page.locator('[data-source-filter="all"]').bounding_box()
            assert filter_box["y"] + filter_box["height"] <= search_box["y"] + 1
            assert search_box["width"] <= 289
            icon_box = await page.locator(".source-search-submit").bounding_box()
            assert icon_box["x"] >= search_box["x"] - 1
            assert icon_box["x"] + icon_box["width"] <= search_box["x"] + search_box["width"] + 1
            await search.fill("no-match-102")
            await search.press("Enter")
            assert await page.locator("[data-source-empty]").is_visible()
            await search.fill(source.name[:10])
            await page.locator(".source-search-submit").click()
            assert await page.locator("[data-source-row]").first.is_visible()
            await expect(page.get_by_role("columnheader", name="Доступ")).to_have_count(0)
            await expect(page.locator(".source-name-line .source-access-dot").first).to_be_visible()
            catalog_url = page.url
            assert "source_query=" in catalog_url
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.reload()
            for width, height in ((390, 844), (1440, 900)):
                await page.set_viewport_size({"width": width, "height": height})
                for theme, motion in (("light", "no-preference"), ("dark", "reduce")):
                    await page.emulate_media(reduced_motion=motion)
                    await page.evaluate("theme => window.AppTheme.setMode(theme)", theme)
                    await page.locator("[data-source-search]").fill("no-match-102")
                    assert await page.locator("[data-source-empty]").is_visible()
                    await page.locator("[data-source-search]").fill(source.name[:10])
                    assert await page.locator("[data-source-row]").first.is_visible()
                    assert await page.locator(".sources-table-wrap").evaluate(
                        "el=>el.clientWidth <= innerWidth && el.getBoundingClientRect().right <= innerWidth + 1"
                    )
                    assert await page.locator(".sources-table th").first.evaluate(
                        "el=>getComputedStyle(el).whiteSpace==='nowrap'"
                    )
                    await page.locator('[data-source-filter="disabled"]').click()
                    assert await page.locator("[data-source-empty]").is_visible()
                    await page.locator('[data-source-filter="all"]').click()
            row = page.locator('[data-source-row~="collection"]')
            usage = row.locator("[data-source-usage]")
            await expect(usage).to_have_count(0)
            actions = row.locator("[data-source-actions-menu]")
            await expect(actions.locator("[data-source-usage]")).to_have_count(0)
            cells = row.locator("td")
            cell_widths = "cells => cells.map(cell => cell.getBoundingClientRect().width)"
            widths_before = await cells.evaluate_all(cell_widths)
            await actions.locator("[data-popover-trigger]").click()
            button = row.locator("[data-source-check] button")
            await button.click()
            assert await button.is_disabled()
            await button.evaluate("button => button.form.requestSubmit()")
            release.set()
            output = row.locator("output").filter(has_text="Страница найдена")
            await expect(output).to_be_visible()
            await expect(output).to_contain_text(check_diagnostic)
            assert await cells.evaluate_all(cell_widths) == widths_before
            assert await button.is_enabled()
            assert calls == ["groups.getById"]
            await page.locator("[data-source-dialog-url]").first.click()
            await page.locator("#source-detail-dialog[open] #source-detail-body").wait_for()
            await page.keyboard.press("Escape")
        finally:
            await browser.close()


@pytest.mark.tenancy
async def test_connected_folder_is_only_visible_to_its_authorized_owner(catalog_owner):
    from app.core.database import async_session_maker
    from app.integrations.catalog import CATALOG_VERSION
    from app.models import WorkspaceConnection
    from app.models.integrations import WorkspaceConnectionSecret
    from app.utils.crypto import encrypt_secret

    client, source, user = catalog_owner
    row = WorkspaceConnection(
        tenant_id=source.tenant_id,
        owner_user_id=user.id,
        platform="email",
        provider_id="mailru_mail",
        auth_method="app_password",
        schema_version=CATALOG_VERSION,
        label="Synthetic mailbox",
        account_key="catalog@example.invalid",
        is_active=True,
        config={"imap_folders": ["TeamFolder102"]},
        state="verified",
    )
    async with async_session_maker() as db, db.begin():
        db.add(row)
        await db.flush()
        db.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=encrypt_secret("synthetic-secret")))
    try:
        page = await client.get("/web/sources")
        assert "TeamFolder102" in page.text and "Synthetic mailbox" in page.text
        assert 'data-source-row="connected"' in page.text
        assert "synthetic-secret" not in page.text and "credential_pin" not in page.text
        async with await _client() as outsider:
            account, workspace = await _register(outsider, "MailboxOther")
            try:
                await _login(outsider, account.username)
                assert "TeamFolder102" not in (await outsider.get("/web/sources")).text
            finally:
                await _drop(account, workspace)
    finally:
        async with async_session_maker() as db, db.begin():
            await db.delete(row)


async def test_catalog_renewal_guard_resets_and_never_uses_refresh(monkeypatch):
    from app.services.social import vk_connections
    from app.services.social.vk_access import VKSelection

    calls = []

    async def refresh(user_id):
        calls.append(user_id)
        return None

    monkeypatch.setattr(vk_connections, "_renew_if_expiring", refresh)

    async def expired():
        return await vk_connections._renew_expired_selection(
            VKSelection("user", 1), tenant_id=1, actor_id=2, include_credential=False, canonical_read=True
        )

    with vk_connections.without_vk_renewal():
        assert await expired() is None
        assert not calls
    assert await expired() is None
    assert calls == [2]


@pytest.mark.tenancy
async def test_first_chat_turn_immediately_shows_source_confirmation(catalog_owner, monkeypatch):
    from uuid import uuid4

    from app.agent import runtime

    client, source, _ = catalog_owner

    async def model(messages, specs, **kwargs):
        assert any(tool["function"]["name"] == "source_delete" for tool in specs)
        return {
            "content": "",
            "tool_calls": [{"id": uuid4().hex, "name": "source_delete", "arguments": {"source_id": source.id}}],
        }

    monkeypatch.setattr(runtime, "_chat", model)
    headers = {"Accept": "application/json"}
    response = await client.post(
        "/web/chat",
        data={"_csrf": await _csrf(client, "/web/chat"), "text": "Подготовь удаление источника"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["awaiting_confirmation"] is True
    assert (await client.get("/web/chat", headers=headers)).json()["awaiting_confirmation"] is True
    with tenant_scope(source.tenant_id), service_permission_scope("source", "view"):
        assert await Source.objects.get(id=source.id) is not None


@pytest.mark.tenancy
@pytest.mark.parametrize(
    ("platform", "kind", "external_id"),
    [("vk", "group", "club123"), ("telegram", "channel", "@example_channel")],
)
async def test_first_source_uses_the_authenticated_catalog_create_form(monkeypatch, platform, kind, external_id):
    calls = []

    async def unexpected_provider(self, method, params, **kwargs):
        calls.append(method)
        raise AssertionError("Opening or creating a source must not call the provider")

    monkeypatch.setattr(BaseClient, "_make_request", unexpected_provider)
    async with await _client() as client:
        user, tenant_id = await _register(client, "FirstSource")
        source = None
        try:
            await _login(client, user.username)
            empty = await client.get("/web/sources")
            assert empty.status_code == 200
            assert 'href="/web/sources/new"' in empty.text
            assert "data-source-search" not in empty.text
            create = await client.get("/web/sources/new")
            assert create.status_code == 200 and "data-source-create-form" in create.text
            assert external_id in create.text
            assert await _platform_id(platform)
            saved = await client.post(
                "/web/sources",
                data={
                    "_csrf": await _csrf(client, "/web/sources/new"),
                    "name": "First synthetic source",
                    "platform": platform,
                    "source_type": kind,
                    "external_id": external_id,
                    "next": "/web/sources/new",
                },
                follow_redirects=False,
            )
            assert saved.status_code == 302
            with tenant_scope(tenant_id), service_permission_scope("source", "view"):
                source = await Source.objects.filter(tenant_id=tenant_id, external_id=external_id).first()
            assert source is not None and source.owner_user_id == user.id
            assert saved.headers["location"] == "/web/sources"
            filled = await client.get("/web/sources")
            assert "First synthetic source" in filled.text and "data-source-search" in filled.text
            assert not calls
            if platform == "vk":

                async def lookup_group(key):
                    assert key == "123"
                    return {"id": -123}

                assert "Страница найдена" in await vk_identity(
                    type("StubVK", (), {"resolve_group": staticmethod(lookup_group)})(), kind, source.external_id
                )
        finally:
            if source:
                await _drop_source(source.id)
            await _drop(user, tenant_id)
