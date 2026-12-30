"""Registered web chat proposals through authorization, editing and one-use approval."""

import asyncio
import json
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from playwright.async_api import expect
from sqlalchemy import func, select, text, update

from app.agent import runtime
from app.core.database import async_session_maker
from app.models import AgentSession, TenantUser
from app.models.planner import Task, TaskDependency, TaskRun
from app.models.planner.task_run import TaskActivation
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from tests.web.test_p23_t16_process_db import ROOT, chromium_page, signed_in

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
CHAT = "/web/chat"
EDIT = CHAT + "/draft-proposal"
AJAX = {"x-requested-with": "XMLHttpRequest", "accept": "application/json"}


@pytest.fixture
async def source(workspace, monkeypatch):
    with workspace.scope():
        root = await task_service.create(CreateTask(title="Счета"))
    steps = [
        {"key": "root", "title": "Исходная карточка", "output": "Файлы", "reuse_task_id": root.id},
        {"key": "check", "title": "Проверка", "output": "Замечания", "depends_on": ["root"]},
        {"key": "end", "title": "Оповещение", "output": "Сводка", "depends_on": ["check"]},
    ]
    calls = []

    async def model(messages, specs, *, budget=None):
        assert not calls and any(row["role"] == "user" for row in messages)
        assert "task_plan_drafts" in {item["function"]["name"] for item in specs}
        calls.append(True)
        return {"tool_calls": [{"name": "task_plan_drafts", "arguments": {"steps": steps}, "id": "prepare"}]}

    monkeypatch.setattr(runtime, "_chat", model)
    return root


async def begin(client, conversation):
    page = await client.get(CHAT, params={"conversation": conversation})
    assert page.status_code == 200
    token = re.search('name="_csrf" value="([^"]+)"', page.text)[1]
    data = {"_csrf": token, "conversation": conversation}
    message = await send(client, data, "Создай связанные черновики без запуска.")
    assert message["proposal"]["steps"][0]["title"] == "Счета"
    return data, message


async def send(client, data, text):
    result = await client.post(CHAT, headers=AJAX, data={**data, "text": text})
    assert result.status_code == 200
    return result.json()["messages"][-1]


async def latest(client, data):
    result = await client.get(CHAT, headers=AJAX, params={"conversation": data["conversation"]})
    assert result.status_code == 200 and result.json()["conversation_value"] == data["conversation"]
    return result.json()["messages"][-1]


async def inventory(workspace, task_count):
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db:
        for model, count in [(Task, task_count), (TaskRun, 0), (TaskActivation, 0)]:
            assert await db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant)) == count
        edges = await db.scalars(select(TaskDependency).where(TaskDependency.tenant_id == tenant))
        assert sorted(edge.requires for edge in edges) == ([] if task_count == 1 else ["analysis", "success"])


@pytest.mark.parametrize("card", [False, True])
async def test_replace_real_review_once_then_approve_in_same_chat(workspace, source, card):
    async with signed_in(workspace) as client:
        data, message = await begin(client, f"task:{source.id}" if card else "main")
        proposal = message["proposal"]
        steps = deepcopy(proposal["steps"])
        steps[1].update(title="Сверка", output="Расхождения", result_kind="analysis")
        edit = {**data, "intent": proposal["id"], "steps": json.dumps(steps)}
        results = await asyncio.gather(*(client.post(EDIT, headers=AJAX, data=edit) for _ in range(2)))
        assert sorted(response.status_code for response in results) == [200, 409]
        revised = await latest(client, data)
        assert revised["proposal"]["steps"] == steps and revised["proposal"]["id"] != proposal["id"]
        button = revised["options"][0]
        assert button != message["options"][0] and "Расхождения" in revised["content"]
        rejected = await send(client, data, message["options"][0])
        assert rejected["options"][0] == button
        await inventory(workspace, 1)
        assert "создан" in (await send(client, data, button))["content"].lower()
        assert "не подходит" in (await send(client, data, button))["content"]
        assert (await client.post(EDIT, headers=AJAX, data=edit)).status_code == 409
        await inventory(workspace, 3)


async def test_forged_stale_cyclic_or_cross_chat_edits_do_not_replace_review(workspace, source):
    async with signed_in(workspace) as client:
        data, message = await begin(client, f"task:{source.id}")
        proposal = message["proposal"]
        root, check, end = steps = proposal["steps"]
        edit = {**data, "intent": proposal["id"], "steps": json.dumps(steps)}
        for override, code in [
            ({"_csrf": "invalid"}, 403),
            ({"conversation": "main"}, 403),
            ({"intent": "0" * 32}, 409),
            ({"steps": json.dumps([{**root, "reuse_task_id": source.id + 1}, check, end])}, 422),
            ({"steps": json.dumps([root, {**check, "depends_on": ["root", "end"]}, end])}, 422),
            ({"steps": json.dumps([root, {**check, "run_id": 1}, end])}, 422),
        ]:
            result = await client.post(EDIT, headers=AJAX, data={**edit, **override})
            assert result.status_code == code
        assert (await latest(client, data))["proposal"] == proposal
        with workspace.scope():
            await task_service.update(
                source.id, UpdateTask(expected_version=source.version, scope="occurrence", title="Новые счета")
            )
        assert (await client.post(EDIT, headers=AJAX, data=edit)).status_code == 409
        assert "proposal" not in await latest(client, data)
        await inventory(workspace, 1)


async def test_viewer_cannot_revise_after_revocation(workspace, source):
    async with signed_in(workspace) as client:
        data, message = await begin(client, "main")
        proposal = message["proposal"]
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.user.id)
                .values(role_id=workspace.viewer_role, ai_chat_enabled=True)
            )
        edit = {**data, "intent": proposal["id"], "steps": json.dumps(proposal["steps"])}
        assert (await client.post(EDIT, headers=AJAX, data=edit)).status_code == 409
        assert "proposal" not in await latest(client, data)
        await inventory(workspace, 1)


async def test_waiting_for_session_lock_cannot_renew_expired_review(workspace, source):
    async with signed_in(workspace) as client:
        data, message = await begin(client, "main")
        proposal = message["proposal"]
        edit = {**data, "intent": proposal["id"], "steps": json.dumps(proposal["steps"])}
        expires = datetime.now(timezone.utc) + timedelta(seconds=4)
        async with async_session_maker() as db, db.begin():
            row = await db.scalar(
                select(AgentSession).where(
                    AgentSession.tenant_id == workspace.tenants[0].id,
                    AgentSession.channel == "web",
                    AgentSession.chat_id == str(workspace.user.id),
                )
            )
            sid = row.id
            pending = {**row.state["pending_confirmation"], "expires_at": expires.isoformat()}
            row.state = {**row.state, "pending_confirmation": pending}

        async with asyncio.TaskGroup() as requests:
            async with async_session_maker() as blocker, blocker.begin():
                await blocker.scalar(select(AgentSession.id).where(AgentSession.id == sid).with_for_update())
                edit_request = requests.create_task(client.post(EDIT, headers=AJAX, data=edit))
                # Prove PostgreSQL has actually queued the editor on our lock BEFORE expiry.
                wait = text(
                    "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
                while not await blocker.scalar(wait):
                    assert not edit_request.done() and datetime.now(timezone.utc) < expires
                    await asyncio.sleep(0.02)
                remaining = (expires - datetime.now(timezone.utc)).total_seconds()
                assert remaining > 0
                await asyncio.sleep(remaining + 0.05)
        assert edit_request.result().status_code == 409
        async with async_session_maker() as db:
            assert (await db.get(AgentSession, sid)).state["pending_confirmation"] == pending
        assert "proposal" not in await latest(client, data)
        await inventory(workspace, 1)


async def test_model_text_cannot_offer_a_draft_editor(workspace, monkeypatch):
    async def model(messages, specs, *, budget=None):
        assert any(row["role"] == "user" for row in messages) and specs
        return {"content": "Требуется подтверждение: создать черновики №123456789abc."}

    monkeypatch.setattr(runtime, "_chat", model)
    async with signed_in(workspace) as client:
        page = await client.get(CHAT)
        token = re.search('name="_csrf" value="([^"]+)"', page.text)[1]
        data = {"_csrf": token, "conversation": "main"}
        message = await send(client, data, "Расскажи про шаги.")
        assert "123456789abc" in message["content"] and "proposal" not in message
        fake = {**data, "intent": "123456789abc", "steps": "[]"}
        assert (await client.post(EDIT, headers=AJAX, data=fake)).status_code == 409


@pytest.mark.parametrize("width", [390, 1440])
async def test_keyboard_proposal_roundtrip_in_chromium(workspace, source, width):
    if not os.getenv("ALPINE_JS") or not os.getenv("MARKED_JS"):
        pytest.skip("Provide pinned Alpine 3.14.1 and Marked 4.3.0")
    assets = {
        "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js": Path(os.environ["ALPINE_JS"]).read_bytes(),
        "https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js": Path(os.environ["MARKED_JS"]).read_bytes(),
    }

    async def script(route):
        await route.fulfill(
            body=assets[route.request.url],
            content_type="application/javascript",
            headers={"access-control-allow-origin": "*"},
        )

    async with signed_in(workspace) as client:
        data, message = await begin(client, f"task:{source.id}" if width < 600 else "main")
        async with chromium_page(client, width) as page:
            for url in assets:
                await page.route(url, script)
            assert (await page.goto(f"{ROOT}{CHAT}?conversation={data['conversation']}")).status == 200
            edit = page.get_by_role("button", name="Изменить шаги")
            await edit.press("Enter")
            dialog = page.get_by_role("dialog", name="Связанные задачи")
            await expect(dialog).to_be_visible()
            assert await dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert not await dialog.locator("[data-step-key=root]").get_by_label("Название").is_editable()
            await dialog.get_by_role("button", name="Добавить шаг").press("Enter")
            extra = dialog.locator("[data-step-key=step4]")
            await expect(extra.get_by_label("Название")).to_be_focused()
            await extra.get_by_role("button", name="Убрать шаг").press("Enter")
            check = dialog.locator("[data-step-key=check]")
            await check.get_by_label("Название").fill("Сверка")
            await check.get_by_label("Ожидаемый результат").fill("Расхождения")
            await check.locator("[value=analysis]").press("Space")
            await dialog.get_by_role("button", name="Вернуть в чат").press("Enter")
            await expect(dialog).not_to_be_visible()
            button = page.locator(".chat-quick-reply:visible").filter(has_text="Да, подтверждаю")
            await expect(button).not_to_have_text(message["options"][0])
            await expect(button).to_be_visible()
            await page.reload()
            await edit.press("Enter")
            await expect(check.get_by_label("Название")).to_have_value("Сверка")
            await expect(check.locator("[value=analysis]")).to_be_checked()
            await page.keyboard.press("Escape")
            await expect(edit).to_be_focused()
            await inventory(workspace, 1)
            await button.click()
            await expect(page.locator(".agent-msg:visible").filter(has_text="Созданы личные черновики")).to_be_visible()
            await expect(edit).to_have_count(0)
            await inventory(workspace, 3)
