"""The assembled, authenticated chat saves through the real model POST without navigation."""

import base64
import json
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from PIL import Image
from itsdangerous import TimestampSigner
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.models.managers.tenant_manager import tenants
from app.services import chat_attachments
from app.services.ai import personal_catalog
from app.services.task_chat import ChatScope
from app.web import chat
from app.web.perms import WebPerms
from tests.shared.template_shell import shell_user

__source_only__ = True
ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "https://testserver"
FIXTURE_SECRET = "isolated-test-session-only"


@pytest.fixture
def chat_browser_app(monkeypatch, tmp_path):
    user = shell_user(id=8)
    membership = NS(tenant_id=3, user_id=8, channel="web", role=NS(codename="owner"), is_active=True, is_owner=True)
    state = NS(id=3, name="Synthetic workspace", plan="pro", agent_model_id=10, agent_reasoning_effort="none")
    models = {
        identifier: NS(id=identifier, name=name, reasoning_efforts="none,high", provider=NS(api_format="openai"))
        for identifier, name in [(10, "Vision model"), (20, "Text model")]
    }
    calls = []
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager(FIXTURE_SECRET)

    @app.middleware("http")
    async def bind_session(request: Request, call_next):
        # Replace only the actor/tenant lookup boundary. The signed session, WebPerms,
        # CSRF verification, registered request handlers, templates and JS remain real.
        if request.session.get("actor") == user.id:
            request.state.web_user = user
            request.state.tenant = NS(**vars(state))
            request.state.tenant_id = state.id
            request.state.memberships = [membership]
            request.state.web_perms = WebPerms(user, [membership], state.id)
        else:
            request.state.web_perms = WebPerms()
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path in ("/chat", "/web/chat"):
            return HTMLResponse("Unexpected turn", status_code=500)
        return await call_next(request)

    app.add_middleware(SessionMiddleware, secret_key=FIXTURE_SECRET, https_only=True)
    app.mount("/static", StaticFiles(directory=ROOT / "app/static"), name="static")
    app.include_router(chat.router)
    app.include_router(chat.router, prefix="/web")

    @app.get("/embedded-fixture")
    def embedded_parent():
        return HTMLResponse(
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<iframe title="Task chat" src="/web/chat?conversation=task:17&amp;embedded=1"'
            ' style="border:0;width:100%;height:95vh"></iframe>'
        )

    async def conversation(task_id):
        return ChatScope("task" if task_id else "main", "Fixture conversation", None, task_id=task_id)

    async def update(tenant_id, **fields):
        assert tenant_id == state.id
        for key, value in fields.items():
            setattr(state, key, value)
        return NS(**vars(state))

    async def eligible(*, user_id, tenant_id, model_id):
        assert (user_id, tenant_id) == (user.id, state.id)
        if model_id is None:
            return None
        if model_id not in models:
            raise ValueError("Model not in the fixture catalog")
        return models[model_id]

    async def options(*, user_id, tenant_id):
        assert (user_id, tenant_id) == (user.id, state.id)
        return [
            {
                "id": model.id,
                "name": model.name,
                "model_id": f"fixture-{model.id}",
                "provider_name": "Fixture",
                "analyze": ["text", "image"] if model.id == 10 else ["text"],
                "efforts": {"none": "Без размышлений", "high": "Высокая"},
                "is_effective_default": model.id == 10,
            }
            for model in models.values()
        ]

    async def policy(*, tenant_id, user_id, tenant_obj=None):
        assert (user_id, tenant_id) == (user.id, state.id)
        current = models[tenant_obj.agent_model_id or 10]
        return chat_attachments.WorkspaceAttachmentPolicy(
            tenant_id,
            user_id,
            model_id=current.id,
            model_name=current.name,
            model_max_tokens=4096 if current.id == 10 else 2048,
            supports_images=current.id == 10,
            image_unavailable_reason="Текстовая модель не принимает фото." if current.id == 20 else None,
        )

    monkeypatch.setattr(chat.task_chat_service, "conversation", conversation)
    monkeypatch.setattr(chat.task_chat_service, "task_conversation_page", AsyncMock(return_value=([], None)))
    messages = [
        NS(id=n, role="user", content=f"Synthetic transcript message {n}", created_at=None) for n in range(1, 16)
    ]
    monkeypatch.setattr(chat, "_transcript", AsyncMock(return_value=messages))
    monkeypatch.setattr(personal_catalog, "validate_chat_model", eligible)
    monkeypatch.setattr(personal_catalog, "chat_model_options", options)
    monkeypatch.setattr(chat_attachments, "resolve_workspace_attachment_policy", policy)
    monkeypatch.setattr(tenants, "update_by_id", update)
    store = chat_attachments.ChatAttachmentStore(tmp_path / "private-chat-files")
    monkeypatch.setattr(chat_attachments, "attachment_store", store)

    cookie = TimestampSigner(FIXTURE_SECRET).sign(base64.b64encode(json.dumps({"actor": user.id}).encode())).decode()
    return app, state, calls, cookie, store


@pytest.mark.parametrize("embedded,touch", [(False, False), (True, True)])
@pytest.mark.asyncio
async def test_selecting_model_saves_without_replacing_the_chat(chat_browser_app, embedded, touch):
    pw_api = pytest.importorskip("playwright.async_api")
    vendors = {
        "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js": os.getenv("ALPINE_JS"),
        "https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js": os.getenv("MARKED_JS"),
    }
    if not all(vendors.values()):
        pytest.skip("Set ALPINE_JS and MARKED_JS to the pinned offline chat assets")
    app, state, calls, cookie, store = chat_browser_app
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client,
        pw_api.async_playwright() as pw,
    ):
        browser = await pw.chromium.launch(executable_path=os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = await browser.new_context(
            viewport={"width": 390, "height": 844} if touch else {"width": 1280, "height": 900},
            has_touch=touch,
            is_mobile=touch,
        )
        await context.add_cookies([{"name": "session", "value": cookie, "url": ORIGIN, "httpOnly": True}])
        page = await context.new_page()
        page.set_default_timeout(5000)

        async def serve(route):
            request = route.request
            if asset_path := vendors.get(request.url):
                await route.fulfill(path=asset_path, content_type="application/javascript")
                return
            if urlsplit(request.url).netloc != "testserver":
                await route.abort()
                return
            response = await client.request(
                request.method,
                request.url,
                headers=await request.all_headers(),
                content=request.post_data_buffer,
                follow_redirects=False,
            )
            # Unchanged HTTP status and headers from the real ASGI route, never fabricated fetch data.
            await route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        await page.route("**/*", serve)
        url = ORIGIN + ("/embedded-fixture" if embedded else "/web/chat")
        try:
            assert (await page.goto(url)).status == 200
            if embedded:
                await page.frame_locator("iframe").locator(".chat-model-trigger").wait_for()
                scope = page.frames[1]
            else:
                scope = page.main_frame

            picker = scope.locator(".picker-chat")
            trigger = picker.locator("summary")
            textarea = scope.locator("#chat-message-input")
            draft = "Draft must stay here"
            await textarea.fill(draft)
            await scope.wait_for_function("document.querySelector('.chat-page')._x_dataStack?.length")
            if touch:
                assert await scope.evaluate("innerWidth") <= 390
            # A DOM-only marker detects a replacement even at the same URL.
            await scope.evaluate("window.__chatDocumentMarker = 99")
            before = scope.url
            document_loads = len([path for method, path in calls if method == "GET" and path in ("/web/chat", "/chat")])
            detail = picker.locator('[data-detail="20"]')
            file_input = scope.locator('input[type="file"][multiple]')
            assert ".png" in (await file_input.get_attribute("accept") or "")
            png = BytesIO()
            Image.new("RGB", (32, 32), "red").save(png, format="PNG")
            async with page.expect_response(
                lambda response: response.url == ORIGIN + "/web/chat/attachments"
            ) as staged:
                await file_input.set_input_files(
                    {"name": "fixture.png", "mimeType": "image/png", "buffer": png.getvalue()}
                )
            assert (await staged.value).status == 200
            await pw_api.expect(scope.get_by_text("fixture.png", exact=True)).to_be_visible()
            assert len(store.list_staged(tenant_id=3, user_id=8)) == 1

            scroller = scope.locator("[x-ref=messages]" if embedded else ".shell-content")
            if touch:
                await trigger.tap()
            else:
                await trigger.click()
            option = picker.locator('[data-chat-model-option][data-id="20"]')
            if touch:
                await option.tap()
                assert state.agent_model_id == 10
            else:
                await option.focus()
                await option.press("ArrowRight")
            scroll_mark = await scroller.evaluate("el => el.scrollTop")

            async with page.expect_response(lambda response: response.url == ORIGIN + "/chat/model") as saved:
                effort = detail.locator('button[value="20:high"]')
                if touch:
                    await effort.tap()
                else:
                    await effort.press("Enter")
            response = await saved.value
            assert response.status == 200 and response.request.resource_type == "fetch"
            await pw_api.expect(trigger).to_contain_text("Text model")
            await pw_api.expect(trigger).to_be_focused()
            if not embedded:
                await pw_api.expect(scope.locator(".shell-page-heading [data-chat-model]")).to_have_count(0)
            if touch:
                await pw_api.expect(picker).not_to_have_attribute("open", "")
            assert (state.agent_model_id, state.agent_reasoning_effort) == (20, "high")
            assert ".png" not in (await file_input.get_attribute("accept") or "")
            await pw_api.expect(scope.get_by_text("fixture.png", exact=True)).to_be_visible()
            await pw_api.expect(scope.get_by_role("status").filter(has_text="Модель не поддерживает")).to_be_visible()
            assert len(store.list_staged(tenant_id=3, user_id=8)) == 1
            assert await scroller.evaluate("el => el.scrollTop") == scroll_mark
            await textarea.press("Enter")
            await pw_api.expect(textarea).to_have_value(draft)
            assert await scope.evaluate("window.__chatDocumentMarker") == 99
            assert scope.url == before
            assert (
                len([path for method, path in calls if method == "GET" and path in ("/web/chat", "/chat")])
                == document_loads
            )

            # Invalid CSRF is refused by the real handler, without clearing the draft or updating the selection.
            form = scope.locator("#chat-model-form")
            await form.locator('[name="_csrf"]').evaluate("(input) => input.value = 'invalid-token'")
            await trigger.click()
            async with page.expect_response(lambda response: response.url == ORIGIN + "/chat/model") as rejected:
                await picker.locator('[data-chat-model-option][data-id=""]').click()
            assert (await rejected.value).status == 403
            await pw_api.expect(scope.get_by_role("alert").filter(has_text="Сессия истекла")).to_be_visible()
            await pw_api.expect(trigger).to_contain_text("Text model")
            await pw_api.expect(textarea).to_have_value(draft)
            assert await scope.evaluate("window.__chatDocumentMarker") == 99
            assert [path for method, path in calls if method == "POST"] == [
                "/web/chat/attachments",
                "/chat/model",
                "/chat/model",
            ]
            assert len(store.list_staged(tenant_id=3, user_id=8)) == 1

            # A separate explicit reload proves the GET sees the saved server state.
            await page.reload()
            scope = page.frame_locator("iframe") if embedded else page
            await pw_api.expect(scope.locator(".chat-model-trigger")).to_contain_text("Text model")
            await scope.locator(".chat-model-trigger").click()
            await pw_api.expect(scope.locator('[data-detail="20"] button[value="20:high"]')).to_have_attribute(
                "aria-pressed", "true"
            )
        finally:
            await context.close()
            await browser.close()
