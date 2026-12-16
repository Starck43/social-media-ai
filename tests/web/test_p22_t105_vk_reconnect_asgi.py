"""Use real signed Web routes with a synthetic external VK provider only."""

import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import service_permission_scope
from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import Source
from app.models.managers.user_credential_manager import user_credentials
from app.services.social import vk_oauth
from app.services.social.base import BaseClient
from app.services.social.platform_config import catalog_platform_config
from app.types import SourceType
from scripts.rehearse_task_fence import _check_target
from tests.collection.test_web_sources import _drop, _drop_source, _platform_id, _register
from tests.support.schema_guard import require_isolated_schema

_APP = "https://testserver"
_CALLBACK_PATH = "/api/v1/social/callback"
_CALLBACK = _APP + _CALLBACK_PATH
_AUTHORIZE = "/connections/vk/authorize"
_SUBJECT = 42021


@pytest.fixture
async def reconnect_source(monkeypatch):
    root_setting = os.environ.get("T105_RECONNECT_ROOT")
    if not root_setting:
        pytest.skip("private T105 reconnect fixture not requested")
    root = Path(root_setting).resolve(strict=True)
    socket = (root / "socket").resolve(strict=True)
    assert root.name.startswith("t105-reconnect-") and socket.parent == root
    for path in (root, socket, root / "data"):
        info = path.stat()
        assert info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode) and not (info.st_mode & 0o077)
    dsn = make_url(settings.POSTGRES_URL)
    assert dsn.database == "t105_reconnect" and dsn.host is None and dsn.query["host"] == str(socket)
    assert dsn.password is None and require_isolated_schema() == "t12_drill"
    async with async_session_maker() as db:
        await _check_target(db)
        assert await db.scalar(text("SELECT current_database()")) == "t105_reconnect"
        assert Path(await db.scalar(text("SHOW data_directory"))).resolve() == root / "data"
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0181"]

    monkeypatch.setattr(settings, "VK_APP_ID", "42020")
    monkeypatch.setattr(settings, "VK_REDIRECT_URI", _CALLBACK)
    # Use the existing synthetic user/source fixtures; Chromium signs in on its
    # own through real Web login below. Do not transfer cookies from this client.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_application()), base_url=_APP, follow_redirects=True
    ) as client:
        actor, tenant = await _register(client, "VKReconnectFixture")
        source = None
        try:
            platform_id = await _platform_id("vk")
            with tenant_scope(tenant), service_permission_scope("source", "create"):
                source = await Source.objects.create(
                    tenant_id=tenant,
                    platform_id=platform_id,
                    source_type=SourceType.GROUP,
                    external_id=f"club{actor.id}",
                    name="Синтетический источник",
                    owner_user_id=actor.id,
                    params={"mode": "pull", "token_owner": actor.id},
                    is_active=True,
                )
            previous = await user_credentials.store(
                user_id=actor.id, platform="vk", kind="user_token", secret="synthetic-before-reconnect"
            )
            expiry = datetime.now(timezone.utc) - timedelta(days=1)
            await user_credentials.update_by_id(previous.id, expires_at=expiry)
            yield actor, source, expiry
        finally:
            if source:
                await _drop_source(source.id)
            await _drop(actor, tenant)


@pytest.mark.tenancy
async def test_signed_reconnect_callbacks_reload_only_the_authenticated_fragment(reconnect_source, monkeypatch):
    from playwright.async_api import async_playwright, expect

    actor, source, expired = reconnect_source
    source_path = f"/web/sources/{source.id}"
    fragment = f"{source_path}/dialog"
    provider = catalog_platform_config("vk")
    external_authorize = provider["oauth_base_url"] + "/authorize"
    external_exchange = provider["oauth_token_url"]
    outcomes = iter(("cancel", "check"))
    exchanges = []
    events = []

    async def unexpected_provider_call(*args, **kwargs):
        raise AssertionError("Provider API was invoked outside the synthetic OAuth boundary")

    monkeypatch.setattr(BaseClient, "_make_request", unexpected_provider_call)

    async def provider_exchange(request):
        assert request.method == "POST" and str(request.url) == external_exchange
        exchanges.append(request.method)
        return httpx.Response(
            200,
            json={
                "access_token": "synthetic-fixture-placeholder",
                "expires_in": 3600,
                "scope": "vkid.personal_info",
                "user_id": _SUBJECT,
            },
        )

    def provider_client(**options):
        return httpx.AsyncClient(transport=httpx.MockTransport(provider_exchange), trust_env=False, **options)

    # Keep real config validation, PKCE/state creation, callback and vault manager.
    # Swap only the VK module's external HTTP factory, not global HTTPX.
    monkeypatch.setattr(vk_oauth, "httpx", SimpleNamespace(AsyncClient=provider_client, HTTPError=httpx.HTTPError))

    async with httpx.ASGITransport(app=create_application()) as application, async_playwright() as pw:

        async def serve(route):
            request = route.request
            parts = urlsplit(request.url)
            address = f"{parts.scheme}://{parts.netloc}{parts.path}"
            if address == external_authorize and request.method == "GET" and request.is_navigation_request():
                flow = parse_qs(parts.query)
                assert flow.get("redirect_uri") == [_CALLBACK] and flow.get("code_challenge_method") == ["S256"]
                assert flow.get("client_id") == ["42020"] and len(flow.get("state", ())) == 1
                outcome = next(outcomes)
                events.append(("provider", outcome))
                reply = {"error": "access_denied"} if outcome == "cancel" else {"code": "synthetic-code"}
                reply["state"] = flow["state"][0]
                await route.fulfill(status=302, headers={"location": f"{_CALLBACK}?{urlencode(reply)}"})
                return
            if f"{parts.scheme}://{parts.netloc}" != _APP:
                await route.abort()
                return
            if request.method != "GET" and (request.method, parts.path) != ("POST", "/web/login"):
                await route.abort()
                return
            incoming = await request.all_headers()
            headers = {
                key: incoming[key]
                for key in (
                    "accept",
                    "cookie",
                    "origin",
                    "referer",
                    "content-type",
                    "sec-fetch-site",
                    "x-source-reconnect",
                )
                if key in incoming
            }
            # Pass the browser's headers directly to ASGI; no HTTPX cookie jar.
            response = await application.handle_async_request(
                httpx.Request(request.method, request.url, headers=headers, content=request.post_data_buffer)
            )
            try:
                body = await response.aread()
                if parts.path in (_AUTHORIZE, _CALLBACK_PATH, fragment):
                    assert "session=" in incoming.get("cookie", "")
                    assert response.status_code == 200
                    if parts.path in (_AUTHORIZE, _CALLBACK_PATH):
                        assert response.headers.get("cache-control") == "no-store"
                    if parts.path == _AUTHORIZE:
                        assert incoming.get("x-source-reconnect") == "1"
                    if parts.path == _CALLBACK_PATH:
                        assert response.headers.get("referrer-policy") == "no-referrer"
                        assert b"synthetic-fixture-placeholder" not in body
                    events.append((parts.path, response.status_code))
                cookies = response.headers.get_list("set-cookie")
                assert len(cookies) <= 1, "ASGI bridge requires a single signed browser cookie per response"
                await route.fulfill(
                    status=response.status_code,
                    headers={
                        key: value
                        for key, value in response.headers.items()
                        if key not in ("content-length", "transfer-encoding", "connection")
                    },
                    body=body,
                )
            finally:
                await response.aclose()

        browser = await pw.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
            args=[
                "--disable-background-networking",
                "--disable-component-update",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ],
        )
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
            await context.route("**/*", serve)
            page = await context.new_page()
            page.set_default_timeout(8000)
            await page.goto(f"{_APP}/web/login?{urlencode({'next': source_path})}")
            await page.locator("#username").fill(actor.username)
            await page.locator("#password").fill("secret-password-1")
            await page.locator('form[action="/web/login"]').get_by_role("button", name="Войти", exact=True).click()
            await page.wait_for_url(_APP + source_path)
            editor = page.locator("#source-name")
            await editor.fill("Несохранённый синтетический черновик")
            link = page.locator("[data-vk-reconnect]")
            await expect(link).to_have_text("Войти в VK заново")
            await link.click()
            await expect(page.locator("[data-vk-result]")).to_contain_text("Вход отменён")
            await expect(editor).to_have_value("Несохранённый синтетический черновик")
            assert page.url == _APP + source_path
            assert not exchanges
            assert events == [(_AUTHORIZE, 200), ("provider", "cancel"), (_CALLBACK_PATH, 200)]
            before = await user_credentials.newest_status_metadata(user_id=actor.id, platform="vk", kind="user_token")
            assert before.expires_at == expired
            await expect(link).not_to_have_attribute("aria-disabled", "true")
            await link.click()
            await expect(page.locator("[data-vk-result]")).to_contain_text("Подключение VK подтверждено")
            await expect(page.locator("[data-source-connection]")).to_have_attribute(
                "data-connection-state", "connected"
            )
            await expect(editor).to_have_value("Несохранённый синтетический черновик")
            assert page.url == _APP + source_path
            assert exchanges == ["POST"]
            assert events[3:] == [(_AUTHORIZE, 200), ("provider", "check"), (_CALLBACK_PATH, 200), (fragment, 200)]
            current = await user_credentials.newest_status_metadata(user_id=actor.id, platform="vk", kind="user_token")
            assert current.meta.get("user_id") == _SUBJECT and current.expires_at > expired
        finally:
            await browser.close()
