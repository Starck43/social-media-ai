"""Same-name survivor roles on real Jinja surfaces, with synthetic review projection."""

import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from app.admin.csrf import CSRFTokenManager
from app.web import contacts
from tests.shared.template_shell import shell_perms, shell_user
from tests.unit_web.test_dashboard_overview import _offer, _render

__source_only__ = True

PEOPLE = [
    {"id": 4, "name": "Same name", "created_on": "20.12.2026"},
    {"id": 5, "name": "Same name", "created_on": "21.12.2026"},
]
REVIEW = {
    "contact_merge_review": [{"id": 3, "source": PEOPLE[0], "target": PEOPLE[1]}],
    "contact_merge_workspace": 7,
    "contact_merge_choices": PEOPLE[:1],
    "contact_merge_next": 4,
    "contact_merge_outcomes": [{"id": 8, "state": "approved"}],
}


@pytest.fixture
def web(monkeypatch):
    app = FastAPI()
    app.include_router(contacts.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app" / "static"), name="static")
    app.add_middleware(SessionMiddleware, secret_key="fixture-only")
    app.state.csrf_manager = CSRFTokenManager(secret_key="fixture-only", expire_minutes=60)

    @app.middleware("http")
    async def fixture_actor(request, call_next):
        request.state.web_perms = shell_perms(can=lambda *_: True)
        return await call_next(request)

    @app.get("/web/")
    async def fixture_today(request: Request):
        # Use the real Today template and identical projection. Dashboard data selection is mocked.
        return HTMLResponse(_render(_offer(), real_base=True, request=request, user=shell_user(id=7), **REVIEW))

    monkeypatch.setattr(
        contacts,
        "list_contacts",
        AsyncMock(
            return_value={
                "items": [{"id": row["id"], "display_name": row["name"], "standing": "normal"} for row in PEOPLE],
                "next_before_id": None,
            }
        ),
    )
    monkeypatch.setattr(contacts, "require_contact_permission", lambda *_: None)
    monkeypatch.setattr(contacts, "review_context", AsyncMock(return_value=REVIEW))
    monkeypatch.setattr(contacts, "local_merge_available", lambda: True)
    monkeypatch.setattr(contacts, "current_tenant_id", lambda: 7)
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def transaction():
        yield object()

    async def search(session, *, query, before_id):
        if query == "5" or before_id == 4:
            return {"items": PEOPLE[1:], "next_before_id": None}
        return {"items": PEOPLE[:1], "next_before_id": 4}

    monkeypatch.setattr(contacts, "async_session_maker", transaction)
    monkeypatch.setattr(contacts, "search_local_merge_choices", search)
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(("width", "theme"), [(390, "light"), (1280, "dark")])
async def test_same_names_show_exact_roles_in_both_views(web, width, theme):
    from playwright.async_api import async_playwright, expect

    async with (
        AsyncClient(transport=ASGITransport(app=web), base_url="http://fixture.test") as client,
        async_playwright() as playwright,
    ):
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH"), args=["--no-sandbox"]
        )
        context = await browser.new_context(viewport={"width": width, "height": 850}, color_scheme=theme)
        methods = []

        async def serve(route):
            request = route.request
            if not request.url.startswith("http://fixture.test/"):
                await route.abort()
                return
            assert request.method == "GET" or request.url.endswith("/web/contacts/review/choices")
            methods.append(request.method)
            response = await client.request(
                request.method, request.url, content=request.post_data_buffer, headers=request.headers
            )
            await route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))

        await context.route("**/*", serve)
        page = await context.new_page()
        for path in ("/web/contacts", "/web/"):
            await page.goto("http://fixture.test" + path, wait_until="domcontentloaded")
            decision = page.locator("[data-contact-merge-decision='3']")
            await expect(decision.get_by_text("Присоединить", exact=True)).to_be_visible()
            await expect(decision.get_by_text("Оставить", exact=True)).to_be_visible()
            await expect(decision.locator("[data-merge-source='4']")).to_contain_text("Same name · №4")
            await expect(decision.locator("[data-merge-target='5']")).to_contain_text("Same name · №5")
            await expect(decision.get_by_role("button", name="Объединить, оставить №5")).to_be_visible()
            await expect(page.locator("[data-contact-merge-outcome='8']")).to_contain_text("Объединение подтверждено")
            assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
            if path.endswith("contacts"):
                await page.get_by_text("Предложить объединение контактов", exact=True).click()
                source = page.locator("#merge-source-trigger")
                target = page.locator("#merge-target-trigger")
                await source.click()
                await page.locator("#merge-source-popover [data-popover-option='4']").click()
                await target.click()
                await page.locator("#merge-target-popover input[type=search]").fill("5")
                await expect(page.locator("#merge-target-popover [data-popover-option='5']")).to_be_visible()
                await page.locator("#merge-target-popover input[type=search]").press("ArrowDown")
                await page.keyboard.press("Enter")
                await expect(page.locator("input[name=source]")).to_have_value("4")
                await expect(page.locator("input[name=target]")).to_have_value("5")
                await expect(source).to_contain_text("№4 · 20.12.2026")
                await expect(target).to_contain_text("№5 · 21.12.2026")
                # Resolve uses the existing confirmation dialog rather than direct POST.
                await decision.get_by_role("button", name="Объединить, оставить №5").click()
                await expect(page.locator("[data-confirm-cancel]")).to_be_visible()
                await page.locator("[data-confirm-cancel]").click()
        assert set(methods) <= {"GET", "POST"}
        await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [False, True])
async def test_reconciliation_navigation_without_proposals(web, monkeypatch, allowed):
    monkeypatch.setattr(contacts, "review_context", AsyncMock(return_value={}))

    def require(action):
        if not allowed:
            raise PermissionError

    monkeypatch.setattr(contacts, "require_contact_permission", require)
    async with AsyncClient(transport=ASGITransport(app=web), base_url="http://fixture.test") as client:
        response = await client.get("/web/contacts")
        assert response.status_code == 200
        assert ('href="/web/contacts/merge"' in response.text) is allowed
