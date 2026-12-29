"""Rendered F2 grant management POSTs and bounded owner adoption choices."""

import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from app.admin.csrf import CSRFTokenManager
from app.web import contact_profiles
from tests.shared.template_shell import shell_perms, shell_user

__source_only__ = True
FIRST = "11111111-1111-4111-8111-111111111111"
OLDER = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def web(monkeypatch):
    app = FastAPI()
    app.include_router(contact_profiles.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app" / "static"), name="static")
    app.add_middleware(SessionMiddleware, secret_key="fixture-only")
    app.state.csrf_manager = CSRFTokenManager(secret_key="fixture-only", expire_minutes=60)

    @app.middleware("http")
    async def fixture_actor(request, call_next):
        request.state.web_perms = shell_perms(can=lambda *_: True)
        request.state.web_user = shell_user(id=3)
        request.state.tenant = SimpleNamespace(id=7, name="Synthetic", timezone="Europe/Moscow")
        return await call_next(request)

    @asynccontextmanager
    async def transaction():
        yield "fixture-session"

    active = {FIRST: "pending", OLDER: "applied"}

    async def grants(session, *, before_id):
        refs = [OLDER] if before_id == 51 else [FIRST]
        return {
            "items": [
                {"ref": ref, "contact_id": 9, "state": active[ref], "label": "Chosen"}
                for ref in refs
                if active[ref] != "revoked"
            ],
            "next_before_id": 51 if before_id is None else None,
            "workspace_id": 7,
        }

    async def change(session, *, workspace_id, grant_id):
        assert workspace_id == 7 and session == "fixture-session"
        active[grant_id] = "applied"

    async def revoke(session, *, workspace_id, grant_id):
        assert workspace_id == 7 and session == "fixture-session"
        active[grant_id] = "revoked"

    choices = AsyncMock(
        return_value={
            "items": [{"ref": FIRST, "contact_id": 9, "state": "pending", "label": "Chosen"}],
            "next_before_id": 51,
        }
    )
    confirm, revoke_mock = AsyncMock(side_effect=change), AsyncMock(side_effect=revoke)
    monkeypatch.setattr(contact_profiles.settings, "CONTACT_PROFILE_SHARING_ENABLED", True)
    monkeypatch.setattr(contact_profiles, "current_tenant_id", lambda: 7)
    monkeypatch.setattr(
        contact_profiles, "async_session_maker", SimpleNamespace(begin=transaction, __call__=transaction)
    )

    class SessionFactory:
        begin = staticmethod(transaction)

        def __call__(self):
            return transaction()

    monkeypatch.setattr(contact_profiles, "async_session_maker", SessionFactory())
    monkeypatch.setattr(
        contact_profiles,
        "list_contacts",
        AsyncMock(
            return_value={
                "items": [{"id": 9, "display_name": "Chosen"}],
                "next_before_id": None,
            }
        ),
    )
    monkeypatch.setattr(contact_profiles, "my_grants", grants)
    monkeypatch.setattr(contact_profiles, "confirm_shared_profile", confirm)
    monkeypatch.setattr(contact_profiles, "revoke_shared_profile", revoke_mock)
    monkeypatch.setattr(contact_profiles, "adoption_grant_choices", choices)
    return SimpleNamespace(app=app, confirm=confirm, revoke=revoke_mock, choices=choices)


@pytest.mark.asyncio
async def test_choices_reject_stale_workspace_and_returns_only_redacted_grant_refs(web):
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        # Generate CSRF token using same server manager as rendered form.
        token = web.app.state.csrf_manager.generate_token()
        url = "/web/contacts/profiles/adoption-choices"
        denied = await client.post(url, data={"workspace_id": 8, "_csrf": token})
        assert denied.status_code == 403
        web.choices.assert_not_awaited()
        for operation in ("share", "revoke"):
            denied = await client.post(
                f"/web/contacts/profiles/{FIRST}",
                data={"workspace_id": 8, "_csrf": token, "operation": operation},
            )
            assert denied.status_code == 403
        web.confirm.assert_not_awaited()
        web.revoke.assert_not_awaited()
        response = await client.post(
            url,
            data={
                "workspace_id": 7,
                "_csrf": token,
                "before_id": 51,
                "connection_ids": [5, 6],
            },
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["items"] == [{"ref": FIRST, "contact_id": 9, "state": "pending", "label": "Chosen"}]
        web.choices.assert_awaited_once_with("fixture-session", before_id=51, connection_ids=[5, 6])


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_apply_revoke_rendered_post_and_older_grant_navigation(web, width):
    from playwright.async_api import async_playwright, expect

    async with (
        AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client,
        async_playwright() as playwright,
    ):
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH"), args=["--no-sandbox"]
        )
        context = await browser.new_context(viewport={"width": width, "height": 850})

        async def serve(route):
            request = route.request
            if not request.url.startswith("http://fixture.test/"):
                await route.abort()
                return
            response = await client.request(
                request.method,
                request.url,
                headers=request.headers,
                content=request.post_data_buffer,
                follow_redirects=True,
            )
            if request.method == "POST":
                assert [item.status_code for item in response.history] == [303]
                assert response.url.path == "/web/contacts/profiles"
            await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        await context.route("**/*", serve)
        page = await context.new_page()
        await page.goto("http://fixture.test/web/contacts/profiles", wait_until="domcontentloaded")
        first = page.locator(f'form[action="/web/contacts/profiles/{FIRST}"]')
        await expect(first.locator('input[name="workspace_id"]')).to_have_value("7")
        await expect(first.get_by_label("Идентификатор разрешения для задачи")).to_have_value(FIRST)
        await first.get_by_role("button", name="Применить").click()
        await expect(first.get_by_text("Контакт №9 · Подключён")).to_be_visible()
        web.confirm.assert_awaited_once_with("fixture-session", workspace_id=7, grant_id=FIRST)
        await page.get_by_role("link", name="Более ранние разрешения").click()
        await page.wait_for_url("**/contacts/profiles?before_id=51#profile-grants")
        older = page.locator(f'form[action="/web/contacts/profiles/{OLDER}"]')
        await expect(older.locator('input[name="workspace_id"]')).to_have_value("7")
        await expect(older.locator('input[name="grant_before_id"]')).to_have_value("51")
        await older.get_by_role("button", name="Отозвать").click()
        await expect(page.get_by_text("Нет разрешений на этой странице.")).to_be_visible()
        web.revoke.assert_awaited_once_with("fixture-session", workspace_id=7, grant_id=OLDER)
        assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        await browser.close()
