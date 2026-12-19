"""Authenticated browser smoke: Chromium drives the real ASGI/PG route with transport doubles."""

import base64
import json
import os
import shutil
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner

from app.core.config import settings
from app.main import create_application
from app.services.collection import population
from app.services.social.connector_authorizations import VerifiedTelegramResult, record_telegram_result
from app.utils.token import create_access_token
from tests.shared.connector_accounts import connector_actor, connector_data  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_seeded_browser_telegram_catalog_and_search(connector_data, monkeypatch):
    from playwright.async_api import async_playwright

    with connector_actor(connector_data) as actor:
        _, grant = await record_telegram_result(
            **actor,
            result=VerifiedTelegramResult(subject_id=911119, api_id=321, api_hash="test-only", session="SYNTHETIC"),
        )
    calls = []

    class Transport:
        async def search_groups(self, query, **scope):
            assert scope["tenant_id"] == actor["tenant_id"] and scope["actor_id"] == actor["actor_id"]
            assert (
                scope["grant_id"] == grant["grant_id"]
                and scope["authorization_revision"] == grant["authorization_revision"]
            )
            calls.append(query)
            return [{"external_id": "-100555", "name": "Synthetic public channel", "screen_name": "test_channel"}]

    async def client_for(key):
        assert key == "telegram"
        return Transport()

    monkeypatch.setattr(population, "population_client", client_for)
    root = "https://testserver"
    app = create_application()
    async with async_playwright() as driver, AsyncClient(transport=ASGITransport(app=app), base_url=root) as web:
        chromium = await driver.chromium.launch(
            executable_path=os.getenv("CHROMIUM_EXECUTABLE") or shutil.which("chromium") or None
        )
        try:
            for width, height, theme, member in [(1440, 900, "dark", 0), (390, 844, "light", 1)]:
                user = connector_data.users[member]
                session = {"token": create_access_token(subject=str(user.id))[0], "app_tenant_id": actor["tenant_id"]}
                cookie = (
                    TimestampSigner(settings.SECRET_KEY).sign(base64.b64encode(json.dumps(session).encode())).decode()
                )
                context = await chromium.new_context(viewport={"width": width, "height": height}, color_scheme=theme)
                try:
                    await context.add_cookies(
                        [{"name": "session", "value": cookie, "url": root, "httpOnly": True, "secure": True}]
                    )
                    page = await context.new_page()

                    async def route_local(route):
                        request = route.request
                        parts = urlsplit(request.url)
                        if parts.netloc != "testserver" or request.method != "GET":
                            await route.abort()
                            return
                        headers = await request.all_headers()
                        # Cookies, auth middleware, task route, templates and DB are real.
                        # No external request or test-only authentication endpoint exists.
                        response = await web.get(request.url, headers={"cookie": headers.get("cookie", "")})
                        await route.fulfill(
                            status=response.status_code,
                            content_type=response.headers.get("content-type", "text/plain"),
                            body=response.content,
                        )

                    await page.route("**/*", route_local)
                    response = await page.goto(root + "/web/tasks/discovery/sandbox?platform=telegram&embedded=1")
                    assert response.status == 200
                    form = page.locator("[data-sandbox-form]")
                    assert await form.count() == 1 and await form.locator('[name="city"]').is_disabled()
                    await form.locator('[name="queries"]').fill("synthetic")
                    await form.locator('[name="kinds"][value="community"]').check()
                    await form.locator('[name="kinds"][value="person"]').uncheck()
                    await form.locator("[data-sandbox-run]").click()
                    if member == 0:
                        await page.locator("[data-sandbox-results]").get_by_text("Synthetic public channel").wait_for()
                    else:
                        await page.locator("[data-sandbox-refusal]").get_by_text(
                            "population_auth_required", exact=True
                        ).wait_for()
                        assert await page.locator("[data-sandbox-results]").count() == 0
                finally:
                    await context.close()
        finally:
            await chromium.close()
    assert calls == ["synthetic"]
