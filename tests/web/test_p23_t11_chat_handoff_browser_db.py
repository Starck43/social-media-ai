"""Real-route browser verification of P23-T11 T08 handoff across main, card, and compose chats."""

import json
import os
import re
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from playwright.async_api import async_playwright, expect
from starlette.datastructures import FormData

from app.agent import runtime
from app.core.database import async_session_maker
from app.main import create_application
from app.models.managers.agent_session_manager import agent_sessions
from app.services.file_workspace.connections import create_yandex_connection
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_chat import task_chat_actor_id, task_chat_service
from app.services.task_editor_drafts import read_draft, save_draft
from app.services.task_execution_plans import execution_plan_service
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.web.task_editor import editor_plan
from tests.shared.web_session import session_cookie

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _seed_chat_link(chat_id: str, target_task_id: int, *, wrong_task_id: int | None = None) -> None:
    session = await agent_sessions.get_or_create(channel="web", chat_id=chat_id, kind="private", is_owner=True)
    await session.append("user", "Открой подключение папки диска.")
    text = f"Не хватает папки диска. [Настроить папку диска](/web/tasks/{target_task_id}/automation?step=documents)"
    if wrong_task_id is not None:
        text += f" · [Чужая задача](/web/tasks/{wrong_task_id}/automation?step=documents)"
    await session.append("assistant", text)


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 860}, {"width": 390, "height": 844}])
async def test_t08_handoff_real_main_card_and_compose_routes(workspace, monkeypatch, viewport):
    async def fake_llm(messages, specs, *, budget=None):
        return {"content": "Проверьте подключение папки диска."}

    monkeypatch.setattr(runtime, "_chat", fake_llm)
    tenant_id = workspace.tenants[0].id
    uid = workspace.user.id
    with workspace.scope():
        await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=uid,
            label="Browser Fixture Disk",
            root="/browser-contracts",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        choice = (await eligible_sources("documents"))["sources"][0]

        # 1) Unconfigured documents draft task (tests main chat, unconfigured card fallback, and compose delegate).
        draft_task = await task_service.create(CreateTask(title="Черновик документов"))
        await save_draft(draft_task.id, draft_task.version, {"task_type": "documents", "disk_limit": "33"})
        await task_chat_service.ensure_task_conversation(draft_task.id)

        # 2) Published T08-editable documents task with inline Edit [data-task-resource-open="disk.list_folder"].
        doc_task = await task_service.create(CreateTask(title="Готовая задача документов"))
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await editor_plan(
                session,
                identity,
                FormData([("task_type", "documents"), ("disk_key", choice["disk_key"]), ("disk_limit", "20")]),
            )
        await execution_plan_service.publish(doc_task.id, doc_task.version, json.dumps(plan))
        await task_chat_service.ensure_task_conversation(doc_task.id)

        # Seed real assistant handoff links in main chat and both task chats.
        await _seed_chat_link(str(uid), draft_task.id)
        await _seed_chat_link(task_chat_actor_id(uid, draft_task.id), draft_task.id, wrong_task_id=doc_task.id)
        await _seed_chat_link(task_chat_actor_id(uid, doc_task.id), doc_task.id, wrong_task_id=draft_task.id)

    root = "http://testserver"
    app = create_application()
    offline_marked = (
        "window.marked = { setOptions() {}, parse(md) {"
        " return String(md || '').replace(/\\[([^\\]]+)\\]\\(([^)]+)\\)/g, '<a href=\"$2\">$1</a>');"
        "} };"
    )
    offline_alpine = """
    document.addEventListener('DOMContentLoaded', () => {
        if (typeof chatApp !== 'function') return;
        const host = document.querySelector('[x-data="chatApp()"]');
        if (!host) return;
        const refs = {};
        for (const el of host.querySelectorAll('[x-ref]')) {
            refs[el.getAttribute('x-ref')] = el;
        }
        const instance = chatApp();
        instance.$refs = refs;
        instance.$nextTick = (fn) => queueMicrotask(() => fn.call(instance));
        instance.init();
        const container = refs.messages || host.querySelector('[role="log"]');
        if (container) {
            for (const msg of instance.messages || []) {
                const div = document.createElement('div');
                div.dataset.messageId = String(msg.id || '');
                div.innerHTML = instance.renderMarkdown(msg.content || '');
                container.appendChild(div);
            }
        }
    });
    """
    vendor_paths = {
        "https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js": (os.getenv("MARKED_JS"), offline_marked),
        "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js": (os.getenv("ALPINE_JS"), offline_alpine),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url=root, follow_redirects=True) as client:
        client.cookies.set("session", session_cookie(workspace.user, tenant_id), domain="testserver.local")

        async def serve(route):
            request = route.request
            if request.url in vendor_paths:
                pinned_path, fallback_js = vendor_paths[request.url]
                if pinned_path:
                    await route.fulfill(path=pinned_path, content_type="application/javascript")
                else:
                    await route.fulfill(status=200, content_type="application/javascript", body=fallback_js)
                return
            if urlsplit(request.url).hostname != "testserver":
                await route.abort()
                return
            method = request.method.upper()
            headers = {
                k: v
                for k, v in request.headers.items()
                if k.lower() in {"accept", "content-type", "x-requested-with", "referer", "origin"}
            }
            if method == "GET":
                response = await client.get(request.url, headers=headers)
            elif method == "POST":
                response = await client.post(request.url, content=request.post_data_buffer or b"", headers=headers)
                assert (
                    response.status_code < 400
                ), f"POST {request.url} failed: {response.status_code} {response.text[:300]}"
            else:
                await route.abort()
                return
            await route.fulfill(
                status=response.status_code,
                content_type=response.headers.get("content-type"),
                body=response.content,
            )

        async with async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
            try:
                page = await browser.new_page(viewport=viewport)
                page.set_default_timeout(12000)
                await page.route("**/*", serve)

                # Route 1: Actual main chat (/web/chat) -> navigates to T08 recovery URL and preserves draft.
                resp = await page.goto(f"{root}/web/chat")
                assert resp.status == 200
                main_link = page.locator(f'a[href="/web/tasks/{draft_task.id}/automation?step=documents"]').first
                await expect(main_link).to_be_visible()
                await main_link.click()
                await page.wait_for_url(f"{root}/web/tasks/{draft_task.id}/automation?step=documents")
                await expect(page.locator("[data-folder-panel]")).to_be_visible()
                with workspace.scope():
                    assert (await read_draft(draft_task.id)).get("disk_limit") == "33"

                # Route 2A: Actual task card chat (/web/tasks/{doc_task.id}?tab=agent) -> opens Edit [data-task-resource-open="disk.list_folder"].
                resp = await page.goto(f"{root}/web/tasks/{doc_task.id}?tab=agent")
                assert resp.status == 200
                card_frame = page.frame_locator("[data-hub-agent-frame]")
                card_link = card_frame.locator(f'a[href="/web/tasks/{doc_task.id}/automation?step=documents"]').first
                await expect(card_link).to_be_visible()
                # Wait for host handshake so embedded chat routes through the card host.
                await page.wait_for_timeout(150)
                await card_link.click()
                open_btn = page.locator('[data-task-resource-open="disk.list_folder"]')
                await expect(open_btn).to_have_attribute("aria-expanded", "true")
                await expect(page.locator("#task-type-sidebar")).to_be_visible()
                assert page.url.startswith(f"{root}/web/tasks/{doc_task.id}")

                # Route 2B: Actual task card chat on unconfigured draft (no inline button) -> navigates to T08 recovery URL.
                resp = await page.goto(f"{root}/web/tasks/{draft_task.id}?tab=agent")
                assert resp.status == 200
                draft_card_frame = page.frame_locator("[data-hub-agent-frame]")
                draft_card_link = draft_card_frame.locator(
                    f'a[href="/web/tasks/{draft_task.id}/automation?step=documents"]'
                ).first
                await expect(draft_card_link).to_be_visible()
                await page.wait_for_timeout(150)
                await draft_card_link.click()
                await page.wait_for_url(f"{root}/web/tasks/{draft_task.id}/automation?step=documents")
                await expect(page.locator("[data-folder-panel]")).to_be_visible()
                with workspace.scope():
                    assert (await read_draft(draft_task.id)).get("disk_limit") == "33"

                # Route 3: Actual delegated compose chat (/web/tasks/new -> "Поручить агенту" -> <iframe data-editor-chat>).
                # Remember: task-editor.js triggers a prompt on load; block /web/chat POST so no live LLM is called,
                # and seed the real assistant T08 handoff link in that newly allocated task's conversation.
                resp = await page.goto(f"{root}/web/tasks/new")
                assert resp.status == 200
                await page.locator('input[name="title"]').fill("Делегированный черновик документов")
                delegate_btn = page.locator('button[name="intent"][value="delegate"]').first
                await expect(delegate_btn).to_be_visible()
                await delegate_btn.click()
                compose_frame_el = page.locator("[data-editor-chat]")
                await expect(compose_frame_el).to_be_visible()
                await expect(compose_frame_el).to_have_attribute(
                    "src", re.compile(r"^/web/chat\?conversation=task:\d+&embedded=1$")
                )
                chat_src = await compose_frame_el.get_attribute("src")
                assert chat_src and "conversation=task:" in chat_src
                delegated_task_id = int(chat_src.split("conversation=task:")[1].split("&")[0])
                with workspace.scope():
                    delegated_task = await task_service.get(delegated_task_id)
                    await save_draft(
                        delegated_task_id,
                        delegated_task.version,
                        {"task_type": "documents", "disk_limit": "44"},
                    )
                    await _seed_chat_link(
                        task_chat_actor_id(uid, delegated_task_id),
                        delegated_task_id,
                        wrong_task_id=doc_task.id,
                    )
                # Reload the delegated chat iframe so it renders the seeded T08 handoff link cleanly.
                await compose_frame_el.evaluate("el => { el.src = el.getAttribute('src'); }")
                compose_frame = page.frame_locator("[data-editor-chat]")
                compose_link = compose_frame.locator(
                    f'a[href="/web/tasks/{delegated_task_id}/automation?step=documents"]'
                ).first
                await expect(compose_link).to_be_visible()
                await compose_link.click()
                await page.wait_for_url(f"{root}/web/tasks/{delegated_task_id}/automation?step=documents")
                await expect(page.locator("[data-folder-panel]")).to_be_visible()
                with workspace.scope():
                    assert (await read_draft(delegated_task_id)).get("disk_limit") == "44"
            finally:
                await browser.close()
