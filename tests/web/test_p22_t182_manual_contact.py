"""Source-only ASGI contracts; the write boundary is substituted, never a real database."""

import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from app.admin.csrf import CSRFTokenManager
from app.services.contacts.manual_create import ManualContactConflict
from app.web import contact_create, contacts
from tests.shared.template_shell import shell_perms

__source_only__ = True


@pytest.fixture
def web(monkeypatch):
    app = FastAPI()
    app.include_router(contact_create.router, prefix="/web")
    app.include_router(contacts.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app" / "static"), name="static")
    app.add_middleware(SessionMiddleware, secret_key="synthetic-contact-session")
    app.state.csrf_manager = CSRFTokenManager(secret_key="synthetic-contact-csrf", expire_minutes=60)

    @app.middleware("http")
    async def fixture_grants(request, call_next):
        refused = set(request.headers.get("x-fixture-denied", "").split(","))
        request.state.web_perms = shell_perms(can=lambda model, action: model == "contact" and action not in refused)
        return await call_next(request)

    monkeypatch.setattr(contacts, "list_contacts", AsyncMock(return_value={"items": [], "next_before_id": None}))
    monkeypatch.setattr(contacts, "require_contact_permission", lambda *_: None)
    monkeypatch.setattr("app.web.section_services.section_service_context", AsyncMock(return_value={}))

    write = AsyncMock(return_value=12)
    monkeypatch.setattr(contact_create, "create_manual_contact", write)
    monkeypatch.setattr(contact_create, "current_tenant_id", lambda: 19)
    return app, write


def payload(app, **overrides):
    return {
        "workspace_id": "19",
        "_csrf": app.state.csrf_manager.generate_token(),
        "name": "Синтетический",
        **overrides,
    }


@pytest.mark.asyncio
async def test_manual_form_and_success_have_no_profile_lookup(web):
    app, write = web
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        page = await client.get("/web/contacts/new?email=private-query@example.invalid")
        result = await client.post("/web/contacts/new", data=payload(app, email="person@example.invalid"))
    assert page.status_code == 200
    assert "непроверенные данные" in page.text
    assert "private-query@example.invalid" not in page.text and "connection_id" not in page.text
    assert page.headers["cache-control"] == "private, no-store"
    assert result.status_code == 303 and result.headers["location"] == "/web/contacts"
    write.assert_awaited_once_with(workspace_id=19, name="Синтетический", email="person@example.invalid", phone="")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("form", "denied", "status"),
    [
        ({"_csrf": "bad"}, "", 403),
        ({"workspace_id": "22"}, "", 409),
        ({"verified": "true"}, "", 422),
        ({"connection_id": "1"}, "", 422),
        ({"email": "person@example.invalid"}, "update", 403),
        ({}, "create", 403),
        ({}, "view", 403),
    ],
)
async def test_manual_form_denials_do_not_write(web, form, denied, status):
    app, write = web
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        result = await client.post(
            "/web/contacts/new",
            data=payload(app, **form),
            headers={"x-fixture-denied": denied},
        )
    assert result.status_code == status
    assert "person@example.invalid" not in result.text
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_conflict_never_discloses_existing_contact_or_submitted_pii(web):
    app, write = web
    write.side_effect = ManualContactConflict("Private existing name found: confidential@example.invalid")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        result = await client.post(
            "/web/contacts/new",
            data=payload(app, name="Submitted private name", email="submitted@example.invalid"),
        )
    assert result.status_code == 409 and "Новый контакт не создан" in result.text
    assert "submitted@example.invalid" not in result.text
    assert "Submitted private name" not in result.text
    assert "Private existing name" not in result.text and "confidential@example.invalid" not in result.text
    assert "location" not in result.headers


@pytest.mark.asyncio
async def test_manual_form_rejects_oversize_submission_before_write(web):
    app, write = web
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        result = await client.post("/web/contacts/new", data=payload(app, name="x" * 9000))
    assert result.status_code == 413
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_mobile_manual_form_keyboard_and_rollback_message(web):
    from playwright.async_api import async_playwright, expect

    app, write = web
    write.side_effect = ManualContactConflict("Private candidate")
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client,
        async_playwright() as playwright,
    ):
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH"), args=["--no-sandbox"]
        )
        page = await browser.new_page(viewport={"width": 390, "height": 820})
        methods = []

        async def serve(route):
            request = route.request
            if not request.url.startswith("https://fixture.test/"):
                await route.abort()
                return
            methods.append(request.method)
            response = await client.request(
                request.method,
                request.url,
                content=request.post_data_buffer,
                headers=request.headers,
            )
            await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        await page.route("**/*", serve)
        await page.goto("https://fixture.test/web/contacts", wait_until="domcontentloaded")
        await page.get_by_role("link", name="Создать контакт", exact=True).focus()
        await page.keyboard.press("Enter")
        await page.wait_for_url("**/web/contacts/new")
        await page.get_by_label("Имя").fill("Синтетический")
        await page.get_by_label("Email").fill("mobile@example.invalid")
        assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        await page.get_by_role("button", name="Создать контакт").focus()
        await page.keyboard.press("Enter")
        await expect(page.get_by_role("alert").filter(has_text="Новый контакт не создан")).to_be_visible()
        assert "mobile@example.invalid" not in await page.content()
        assert methods.count("POST") == 1
        write.assert_awaited_once()
        await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("denied", "visible"), [("", True), ("create", False), ("view", False)])
async def test_directory_create_link_requires_both_permissions(web, denied, visible):
    app, write = web
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://fixture.test") as client:
        result = await client.get("/web/contacts", headers={"x-fixture-denied": denied})
    assert (result.status_code == 200 and 'href="/web/contacts/new"' in result.text) is visible
    write.assert_not_awaited()
