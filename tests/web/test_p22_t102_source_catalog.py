"""Authenticated source directory and provider metadata boundary."""

import asyncio
import os
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright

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

    async def transport(self, method, params, **kwargs):
        calls.append(method)
        await asyncio.wait_for(release.wait(), 4)
        return {"response": {"groups": [{"id": 4711}]}}

    monkeypatch.setattr(BaseClient, "_make_request", transport)

    # Serve local assets and authenticated requests with no external network.

    async def serve(route):
        parts = urlsplit(route.request.url)
        if parts.hostname != "testserver":
            await route.abort()
            return
        if parts.path == "/web/tasks/discovery/sandbox":
            await asyncio.wait_for(sandbox_release.wait(), 5)
        if route.request.method == "POST" and parts.path == f"/web/sources/{source.id}/check":
            response = await client.post(
                route.request.url,
                content=route.request.post_data_buffer,
                headers={"content-type": route.request.headers["content-type"]},
            )
        elif route.request.method == "GET":
            response = await client.get(route.request.url)
        else:
            await route.abort()
            return
        await route.fulfill(
            status=response.status_code,
            content_type=response.headers.get("content-type", "text/plain"),
            body=response.content,
        )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            page.set_default_timeout(5000)
            await page.route("**/*", serve)
            await page.goto("http://testserver/web/sources#connect")
            sidebar = page.locator("[data-sources-connect-panel]")
            await sidebar.wait_for(state="visible")
            assert await page.locator("#context-panel").evaluate("el => el.open") is False
            assert await page.locator("[data-chat-handoff]").count() == 0
            assert await sidebar.locator('a[href$="#conn-ws-vk"]').count() == 1
            await sidebar.locator('a[href="/web/tasks/discovery/sandbox"]').click()
            sandbox_dialog = page.locator("[data-unified-editor-dialog]")
            await sandbox_dialog.wait_for(state="visible")
            sandbox_loader = sandbox_dialog.locator("[data-dialog-loader]")
            await sandbox_loader.wait_for(state="visible")
            sandbox_geometry = await sandbox_dialog.evaluate("""el => {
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
                }""")
            assert abs(sandbox_geometry["cx"] - 640) < 2
            assert abs(sandbox_geometry["cy"] - 400) < 2
            assert sandbox_geometry["border"] == "1px 1px 1px 1px"
            assert sandbox_geometry["loaderOverFrame"] is True
            sandbox_release.set()
            sandbox_frame = page.frame_locator("[data-unified-editor-dialog] iframe")
            await sandbox_frame.locator("[data-vk-sandbox]").wait_for()
            await sandbox_loader.wait_for(state="hidden")
            sandbox_panel_style = await sandbox_frame.locator("[data-vk-sandbox]").evaluate("""el => {
                    const style = getComputedStyle(el);
                    return {
                        border: [style.borderTopWidth, style.borderRightWidth,
                            style.borderBottomWidth, style.borderLeftWidth].join(" "),
                        background: style.backgroundColor,
                    };
                }""")
            assert sandbox_panel_style["border"] == "0px 0px 0px 0px"
            assert sandbox_panel_style["background"] == "rgba(0, 0, 0, 0)"
            loaded_geometry = await sandbox_dialog.evaluate("""el => {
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
                }""")
            assert loaded_geometry["height"] > sandbox_geometry["height"]
            assert loaded_geometry["fits"] is True
            assert loaded_geometry["frameFitsHeader"] is True
            assert abs(loaded_geometry["cx"] - 640) < 2
            assert abs(loaded_geometry["cy"] - 400) < 2
            assert "embedded=1" in (await sandbox_dialog.locator("iframe").get_attribute("src"))
            assert "← К задачам" not in await sandbox_frame.locator("body").inner_text()
            await sandbox_dialog.locator('header form[method="dialog"] button').click()
            await sandbox_dialog.wait_for(state="hidden")
            assert page.url.endswith("/web/sources#connect")
            catalog = page.locator("[data-source-catalog]")
            open_width = (await catalog.bounding_box())["width"]
            toggle = page.locator("[data-sources-panel-toggle]")
            await toggle.click()
            assert await sidebar.is_visible() is False
            assert (await catalog.bounding_box())["width"] > open_width
            await toggle.click()
            assert await sidebar.is_visible() is True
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
            assert await page.evaluate("""() => {
                    const th = [...document.querySelectorAll('.sources-table th')]
                        .find(el => el.textContent.trim() === 'Доступ');
                    const td = document.querySelector('.sources-table tbody tr td:nth-child(4)');
                    return [getComputedStyle(th).textAlign, getComputedStyle(td).textAlign];
                }""") == ["center", "center"]
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.reload()
            await page.locator("#context-panel[open]").wait_for()
            assert await page.locator('#context-panel a[href$="#conn-ws-vk"]').count() == 1
            await page.keyboard.press("Escape")
            for width, height in ((390, 844), (1440, 900)):
                await page.set_viewport_size({"width": width, "height": height})
                for theme in ("light", "dark"):
                    await page.evaluate(
                        "theme=>document.documentElement.classList.toggle('dark',theme==='dark')", theme
                    )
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
            await page.locator("[data-source-actions-menu] [data-popover-trigger]").first.click()
            button = page.locator("[data-source-check] button")
            await button.click()
            assert await button.is_disabled()
            await button.evaluate("button => button.form.requestSubmit()")
            release.set()
            await page.locator("output").filter(has_text="Страница найдена").wait_for()
            assert await button.is_enabled()
            assert calls == ["groups.getById"]
            await page.locator("[data-source-dialog-url]").first.click()
            await page.locator("#source-detail-dialog[open] #source-detail-body").wait_for()
            await page.keyboard.press("Escape")
            await page.locator('[data-sources-connect-panel] a[href$="#conn-ws-vk"]').click()
            await page.locator('#conn-ws-vk [data-connector-toggle][aria-expanded="true"]').wait_for()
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
