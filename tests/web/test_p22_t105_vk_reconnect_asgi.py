"""Use real signed Web routes with a synthetic external VK provider only."""

import asyncio
import os
import socket
import stat
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import uvicorn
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

_FIXTURE_ORIGIN = "https://testserver"
_CALLBACK_PATH = "/api/v1/social/callback"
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
    assert settings.ENVIRONMENT == "development", "requires the existing HTTP loopback config"
    # Use the existing synthetic user/source fixtures; Chromium signs in on its
    # own through real Web login below. Do not transfer cookies from this client.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_application()), base_url=_FIXTURE_ORIGIN, follow_redirects=True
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


@asynccontextmanager
async def _serve_loopback(application, listener):
    # Use the actual HTTP stack for both login and the popup callback. No
    # lifespan/startup hooks, proxy trust, external bind or access log.
    class Server(uvicorn.Server):
        def capture_signals(self):
            return nullcontext()

    server = Server(
        uvicorn.Config(
            application,
            host="127.0.0.1",
            port=0,
            lifespan="off",
            proxy_headers=False,
            ws="none",
            access_log=False,
            log_config=None,
            timeout_graceful_shutdown=2,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("private loopback server stopped before ready")
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.tenancy
async def test_signed_reconnect_callbacks_reload_only_the_authenticated_fragment(reconnect_source, monkeypatch):
    from playwright.async_api import TimeoutError as BrowserTimeout
    from playwright.async_api import async_playwright, expect

    actor, source, expired = reconnect_source
    source_path = f"/web/sources/{source.id}"
    fragment = f"{source_path}/dialog"
    watched_paths = {"/web/login", "/", "/web/", source_path, _AUTHORIZE, _CALLBACK_PATH, fragment}
    hops = []
    login_cookies = []
    signed_reads = []
    provider_steps = iter(("cancel", "check"))
    provider_seen = []
    exchanges = []

    async def unexpected_provider_call(*args, **kwargs):
        raise AssertionError("Provider API was invoked outside the synthetic OAuth boundary")

    monkeypatch.setattr(BaseClient, "_make_request", unexpected_provider_call)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        callback = origin + _CALLBACK_PATH
        monkeypatch.setattr(settings, "VK_REDIRECT_URI", callback)
        provider = catalog_platform_config("vk")
        external_authorize = provider["oauth_base_url"] + "/authorize"
        external_exchange = provider["oauth_token_url"]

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

        # Only the external HTTP factory is stubbed; retain real app routes,
        # config validation, PKCE, callback and vault manager.
        monkeypatch.setattr(vk_oauth, "httpx", SimpleNamespace(AsyncClient=provider_client, HTTPError=httpx.HTTPError))
        app = create_application()

        async def observe(scope, receive, send):
            if scope["type"] != "http" or scope["path"] not in watched_paths:
                return await app(scope, receive, send)
            path, method = scope["path"], scope["method"]
            request_headers = scope.get("headers", ())
            signed_cookie_sent = any(
                part.strip().startswith(b"session=")
                for name, value in request_headers
                if name == b"cookie"
                for part in value.split(b";")
            )

            async def send_observed(message):
                if message["type"] == "http.response.start":
                    status = message["status"]
                    headers = message.get("headers", ())
                    # Store only known paths, status and booleans, never
                    # cookie contents, callback queries or provider tokens.
                    hops.append((method, path, status))
                    if method == "POST" and path == "/web/login":
                        login_cookies.append(
                            (
                                signed_cookie_sent,
                                any(key == b"set-cookie" and value.startswith(b"session=") for key, value in headers),
                                (b"location", b"/") in headers,
                            )
                        )
                    elif path in (source_path, _AUTHORIZE, _CALLBACK_PATH, fragment):
                        signed_reads.append((path, signed_cookie_sent))
                    if path in (_AUTHORIZE, _CALLBACK_PATH):
                        assert (b"cache-control", b"no-store") in headers
                    if path == _AUTHORIZE:
                        assert (b"x-source-reconnect", b"1") in request_headers
                    if path == _CALLBACK_PATH:
                        assert (b"referrer-policy", b"no-referrer") in headers
                if message["type"] == "http.response.body" and path == _CALLBACK_PATH:
                    assert b"synthetic-fixture-placeholder" not in message.get("body", b"")
                await send(message)

            await app(scope, receive, send_observed)

        async def provider_only(route):
            request = route.request
            parts = urlsplit(request.url)
            request_origin = f"{parts.scheme}://{parts.netloc}"
            if request_origin == origin:
                await route.continue_()
            elif request_origin + parts.path == external_authorize and request.is_navigation_request():
                flow = parse_qs(parts.query)
                valid = (
                    request.method == "GET"
                    and flow.get("redirect_uri") == [callback]
                    and flow.get("code_challenge_method") == ["S256"]
                    and flow.get("client_id") == ["42020"]
                    and len(flow.get("state", ())) == 1
                )
                assert valid, "Unexpected synthetic provider authorize request shape"
                outcome = next(provider_steps)
                provider_seen.append(outcome)
                reply = {"error": "access_denied"} if outcome == "cancel" else {"code": "synthetic-code"}
                reply["state"] = flow["state"][0]
                await route.fulfill(status=302, headers={"location": f"{callback}?{urlencode(reply)}"})
            else:
                await route.abort()

        def diagnostics():
            return f"HTTP={hops!r}, signed={signed_reads!r}, login={login_cookies!r}, mock={provider_seen!r}, exchanges={len(exchanges)}"

        def oauth_hops():
            return [hop for hop in hops if hop[1] in (_AUTHORIZE, _CALLBACK_PATH, fragment)]

        async with _serve_loopback(observe, listener), async_playwright() as pw:
            browser = await pw.chromium.launch(
                executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
                args=[
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--no-proxy-server",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ],
            )
            phase = "browser context"
            try:
                context = await browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
                await context.route("**/*", provider_only)
                page = await context.new_page()
                page.set_default_timeout(8000)
                phase = "canonical login"
                await page.goto(origin + "/web/login")
                await page.locator("#username").fill(actor.username)
                await page.locator("#password").fill("secret-password-1")
                async with page.expect_response(
                    lambda response: response.url == origin + "/web/login" and response.request.method == "POST"
                ) as posted:
                    await page.locator('form[action="/web/login"]').get_by_role(
                        "button", name="Войти", exact=True
                    ).click()
                assert (await posted.value).status == 302, diagnostics()
                # The pre-login CSRF token need not create a session cookie.
                assert len(login_cookies) == 1 and login_cookies[0][1:] == (True, True), diagnostics()

                phase = "authenticated source navigation"
                response = await page.goto(origin + source_path)
                assert response and response.status == 200 and page.url == origin + source_path, diagnostics()
                assert (source_path, True) in signed_reads, diagnostics()

                phase = "provider cancellation"
                editor = page.locator("#source-name")
                await editor.fill("Несохранённый синтетический черновик")
                link = page.locator("[data-vk-reconnect]")
                await expect(link).to_have_text("Войти в VK заново")
                await link.click()
                await expect(page.locator("[data-vk-result]")).to_contain_text("Вход отменён")
                await expect(editor).to_have_value("Несохранённый синтетический черновик")
                assert page.url == origin + source_path
                assert not exchanges and provider_seen == ["cancel"], diagnostics()
                assert oauth_hops() == [("GET", _AUTHORIZE, 200), ("GET", _CALLBACK_PATH, 200)], diagnostics()
                before = await user_credentials.newest_status_metadata(
                    user_id=actor.id, platform="vk", kind="user_token"
                )
                assert before.expires_at == expired

                phase = "provider success and authenticated fragment"
                await expect(link).not_to_have_attribute("aria-disabled", "true")
                await link.click()
                await expect(page.locator("[data-vk-result]")).to_contain_text("Подключение VK подтверждено")
                await expect(page.locator("[data-source-connection]")).to_have_attribute(
                    "data-connection-state", "connected"
                )
                await expect(editor).to_have_value("Несохранённый синтетический черновик")
                assert page.url == origin + source_path
                assert exchanges == ["POST"] and provider_seen == ["cancel", "check"], diagnostics()
                assert oauth_hops()[2:] == [
                    ("GET", _AUTHORIZE, 200),
                    ("GET", _CALLBACK_PATH, 200),
                    ("GET", fragment, 200),
                ], diagnostics()
                assert all(signed for _, signed in signed_reads), diagnostics()
                current = await user_credentials.newest_status_metadata(
                    user_id=actor.id, platform="vk", kind="user_token"
                )
                assert current.meta.get("user_id") == _SUBJECT and current.expires_at > expired
            except BrowserTimeout:
                pytest.fail(f"{phase} timed out; {diagnostics()}", pytrace=False)
            finally:
                await browser.close()
