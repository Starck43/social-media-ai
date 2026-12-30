"""ASGI routes and Chromium navigation with synthetic authorized projections."""

import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles

from app.admin.csrf import CSRFTokenManager
from app.models.managers.contact_manager import ContactUnavailable
from app.web import communications, contacts
from tests.shared.template_shell import shell_perms

__source_only__ = True


@pytest.fixture
def web(monkeypatch):
    app = FastAPI()
    app.include_router(communications.router, prefix="/web")
    app.include_router(contacts.router, prefix="/web")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app" / "static"), name="static")
    app.add_middleware(SessionMiddleware, secret_key="fixture-only")
    app.state.csrf_manager = CSRFTokenManager(secret_key="fixture-only", expire_minutes=60)

    @app.middleware("http")
    async def fixture_actor(request, call_next):
        denied = set(request.headers.get("x-fixture-denied", "").split(","))
        request.state.web_perms = shell_perms(can=lambda model, action: model not in denied)
        return await call_next(request)

    @asynccontextmanager
    async def session():
        yield object()

    def directory_page(*, limit, before_id):
        assert limit == 50
        return {
            "items": (
                []
                if before_id
                else [dict(id=12, display_name="Анна <пример>", standing="important", preferred_channel="email")]
            ),
            "next_before_id": None if before_id else 12,
        }

    def timeline_page(_session, contact_id, *, limit, cursor, channel):
        assert limit == 25
        if contact_id != 12:
            raise ContactUnavailable("Contact unavailable")
        # HTTP tests substitute the authorized projection, not its repository guards.
        items = [
            _message(1, "email", "Почта", "gmail", "Продажи", 1300),
            _message(2, "telegram", "Telegram", "telegram", "Бот поддержки", 1301),
        ]
        return {
            "contact_id": 12,
            "items": [m for m in items if not cursor and (not channel or m["channel"] == channel)],
            "next_cursor": None if cursor else "opaque-test-cursor",
            "coverage": "partial",
        }

    directory = AsyncMock(side_effect=directory_page)
    timeline = AsyncMock(side_effect=timeline_page)
    inbox = AsyncMock(side_effect=AssertionError("Non-inbox view must not query inbox"))
    evidence = AsyncMock(return_value=[])
    monkeypatch.setattr(communications, "async_session_maker", session)
    monkeypatch.setattr(communications, "list_contacts", directory)
    monkeypatch.setattr(contacts, "list_contacts", directory)
    monkeypatch.setattr(contacts, "require_contact_permission", lambda *_: None)
    monkeypatch.setattr(communications, "list_contact_messages", timeline)
    monkeypatch.setattr(communications, "list_inbox_threads", inbox)
    monkeypatch.setattr(communications, "snippet_rows", evidence)
    monkeypatch.setattr(communications, "current_tenant_id", lambda: 1)
    monkeypatch.setattr("app.web.section_services.section_service_context", AsyncMock(return_value={}))
    return SimpleNamespace(app=app, directory=directory, timeline=timeline, inbox=inbox, evidence=evidence)


def _message(mid, channel, label, provider, account, connection):
    return dict(
        id=mid,
        channel=channel,
        channel_label=label,
        provider_id=provider,
        account_label=account,
        connection_id=connection,
        direction="inbound",
        sent_at=datetime(2026, 12, 29, 12, mid, tzinfo=timezone.utc),
        subject="Пример сообщения",
        is_unavailable=mid == 2,
        original_url="https://mail.google.com/example",
        thread_id=100 + mid,
        thread_href=f"/web/communications?thread_id={100 + mid}#message-{mid}",
    )


@pytest.mark.asyncio
async def test_directory_and_correspondence_are_same_contact_navigation(web):
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        directory = await client.get("/web/contacts")
        index = await client.get("/web/communications?tab=contacts")
        next_page = await client.get("/web/communications?tab=contacts&before_id=12")
        outbox = await client.get("/web/communications?tab=outbox")
    assert directory.status_code == index.status_code == next_page.status_code == outbox.status_code == 200
    for page in (directory, index):
        assert "Анна &lt;пример&gt;" in page.text and 'href="/web/communications/contacts/12"' in page.text
    assert 'action="/web/contacts/12/standing"' in directory.text
    assert 'action="/web/contacts/12/standing"' not in index.text
    assert 'aria-current="page" data-tab="contacts"' in index.text
    assert "before_id=12" in index.text
    assert "data-contacts-empty" in next_page.text
    assert "data-inbox-filter-form" not in outbox.text
    web.inbox.assert_not_awaited()
    web.evidence.assert_awaited_once_with("communication", "cloud")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tab", "missing"),
    [("contacts", "contact"), ("contacts", "unifiedmessage")],
)
async def test_denied_tabs_do_not_load_projections(web, tab, missing):
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        result = await client.get("/web/communications", params={"tab": tab}, headers={"x-fixture-denied": missing})
    assert result.status_code == 403
    assert "Анна" not in result.text
    web.directory.assert_not_awaited()
    web.evidence.assert_not_awaited()


@pytest.mark.asyncio
async def test_outbox_uses_evidence_boundary_without_message_permission(web):
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        result = await client.get(
            "/web/communications?tab=outbox&boundary=local_only", headers={"x-fixture-denied": "unifiedmessage"}
        )
    assert result.status_code == 200
    web.evidence.assert_awaited_once_with("communication", "local_only")
    web.inbox.assert_not_awaited()
    web.directory.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["contact", "unifiedmessage"])
async def test_merge_tab_delegates_to_reconciliation_permission(web, monkeypatch, missing):
    suggestions = AsyncMock(return_value=[])
    monkeypatch.setattr(communications, "suggest_contact_merges", suggestions)
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        result = await client.get("/web/communications?tab=contacts_merge", headers={"x-fixture-denied": missing})
    assert result.status_code == 200 and "data-contacts-merge-panel" in result.text
    suggestions.assert_awaited_once()
    web.inbox.assert_not_awaited()
    web.evidence.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("missing", "visible"), [("botaction", True), ("unifiedmessage", False)])
async def test_directory_history_does_not_require_scheduling_permission(web, missing, visible):
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        result = await client.get("/web/contacts", headers={"x-fixture-denied": missing})
    assert result.status_code == 200
    assert ('href="/web/communications?tab=contacts"' in result.text) is visible
    assert ('href="/web/communications/contacts/12"' in result.text) is visible
    web.directory.assert_awaited_once_with(limit=50, before_id=None)


@pytest.mark.asyncio
async def test_timeline_provenance_filter_and_opaque_cursor(web):
    url = "/web/communications/contacts/12"
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client:
        result = await client.get(url)
        telegram = await client.get(url, params={"channel": "telegram"})
        older = await client.get(url, params={"channel": "telegram", "cursor": "opaque-test-cursor"})
        missing = await client.get("/web/communications/contacts/99")
    assert result.status_code == telegram.status_code == older.status_code == 200
    assert "Продажи" in result.text and "Бот поддержки" in result.text
    assert result.text.index('data-timeline-message="1"') < result.text.index('data-timeline-message="2"')
    assert "История неполная" in result.text
    assert "origin_id=1" in result.text and "origin_id=2" not in result.text
    assert "thread_id=101#message-1" in result.text and "thread_id=102#message-2" in result.text
    assert "Продажи" not in telegram.text
    assert "cursor=opaque-test-cursor&amp;channel=telegram" in telegram.text
    assert "В этом канале сообщений нет" in older.text
    assert missing.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(("width", "theme"), [(390, "light"), (1280, "dark")])
async def test_contact_navigation_in_chromium(web, width, theme):
    from playwright.async_api import async_playwright, expect

    async with (
        AsyncClient(transport=ASGITransport(app=web.app), base_url="http://fixture.test") as client,
        async_playwright() as playwright,
    ):
        browser = await playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"), args=["--no-sandbox"])
        context = await browser.new_context(viewport={"width": width, "height": 850}, color_scheme=theme)
        methods = []

        async def serve(route):
            request = route.request
            if not request.url.startswith("http://fixture.test/"):
                await route.abort()
                return
            methods.append(request.method)
            response = await client.request(request.method, request.url)
            await route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))

        await context.route("**/*", serve)
        page = await context.new_page()
        await page.goto("http://fixture.test/web/communications?tab=contacts", wait_until="domcontentloaded")
        link = page.get_by_role("link", name="История сообщений")
        await link.focus()
        await page.keyboard.press("Enter")
        await page.wait_for_url("**/communications/contacts/12")
        await expect(page.locator("[data-timeline-message]")).to_have_count(2)
        assert await page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
        await page.get_by_role("navigation", name="Каналы истории").get_by_role("link", name="Telegram").click()
        await expect(page.locator("[data-timeline-message]")).to_have_count(1)
        await page.get_by_role("link", name="Более ранние").click()
        await expect(page.get_by_text("В этом канале сообщений нет")).to_be_visible()
        await page.get_by_role("link", name="К списку контактов").click()
        await expect(link).to_be_visible()
        assert methods and set(methods) == {"GET"}
        await browser.close()
