"""Owner journeys via registered chat tools, canonical tasks, worker and authenticated ASGI.

Only the model, cloud transports and native picker are synthetic. The local stage is
a human checkpoint. Its files never become CRM inputs or server-side folder grants.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.async_api import async_playwright, expect
from sqlalchemy import select
from starlette.datastructures import FormData

from app.agent import runtime
from app.agent.quick_replies import split_quick_replies
from app.agent.tools import call_tool
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.main import create_application
from app.models import WorkspaceConnection
from app.models.managers.agent_session_manager import agent_sessions
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.models.planner.task_run import TaskActivation
from app.services import task_run_crm, task_run_disk
from app.services.commands.task_decisions import task_decision_service
from app.services.file_workspace import yandex_reader
from app.services.file_workspace.connections import create_yandex_connection
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.task_chat import task_chat_actor_id, task_chat_service
from app.services.task_editor_drafts import read_draft, save_draft
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_run_prerequisites import activation_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.web.task_editor import editor_plan
from tests.shared.browser_folder_fixtures import PICKER
from tests.shared.web_session import session_cookie
from tests.web.test_p23_t13_service_inputs_db import _portal

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
ROOT = "https://testserver"
LOCAL_MARKER = "p23t14-private-e0c314ef"
DRAFT = {"task_type": "documents", "disk_limit": "17"}


@pytest.fixture
async def journey(workspace, monkeypatch):
    tenant = workspace.tenants[0].id
    actor = workspace.user.id
    calls = []
    replies = []

    async def model(messages, specs, *, budget=None):
        assert any(row["role"] == "user" for row in messages)
        response = replies.pop(0)
        for call in response.get("tool_calls", []):
            assert call["name"] in {item["function"]["name"] for item in specs}
        return response

    def request_tool(tool, arguments):
        replies.append({"tool_calls": [{"name": tool, "arguments": arguments, "id": f"call-{tool}"}]})

    async def chat(text, task=None, tool=None, arguments=None, final=None):
        if tool:
            request_tool(tool, arguments)
        if final:
            replies.append({"content": final})
        answer = await runtime.handle_web_message(
            text,
            tenant_id=tenant,
            user_id=actor,
            conversation_chat_id=task_chat_actor_id(actor, task.id) if task else None,
        )
        assert not replies
        return answer

    async def crm(*, connection_id, tenant_id, actor_id, method_name, params, session):
        assert (tenant_id, actor_id, connection_id) == (tenant, actor, workspace.portal)
        assert method_name == "crm.deal.list" and params["start"] == 0
        assert "/contracts" not in str(params) and LOCAL_MARKER not in str(params)
        calls.append(method_name)
        return {"result": [{"ID": "21"}]}

    def disk(request, *, picker=False):
        assert request.method == "GET" and request.url.params["path"] == "disk:/contracts"
        assert request.url.params["offset"] == "0"
        if picker:
            workspace.listed.append(request.url.params["path"])
        else:
            calls.append("disk.list_folder")
        return httpx.Response(
            200,
            json={
                "path": "disk:/contracts",
                "type": "dir",
                "_embedded": {
                    "offset": 0,
                    "items": [{"path": "disk:/contracts/deal-21.pdf", "name": "deal-21.pdf", "type": "file"}],
                },
            },
        )

    monkeypatch.setattr(runtime, "_chat", model)
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    monkeypatch.setattr(task_run_crm.bitrix24_service, "call_method", crm)
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(disk)) as client,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda request: disk(request, picker=True))) as picker,
    ):
        monkeypatch.setattr(yandex_reader, "YandexMetadataClient", lambda: picker)
        workspace.request_tool = request_tool
        workspace.listed = []
        monkeypatch.setattr(
            task_run_disk,
            "DISK_PROVIDER_FACTORIES",
            {
                "yandex_disk": lambda: task_run_disk.DiskProviderClient("yandex_disk", client),
            },
        )
        with workspace.scope():
            local = await task_service.create(CreateTask(title="Проверить договор на устройстве"))
            await save_draft(local.id, local.version, DRAFT)
        workspace.local = local
        workspace.chat = chat
        workspace.calls = calls
        yield workspace


def _button(text):
    _, options = split_quick_replies(text)
    assert len(options) == 3 and options[-1] == "Отмена" and options[0].startswith("Да, подтверждаю")
    return options[0]


async def _rows(model, tenant):
    async with async_session_maker() as db:
        return list(await db.scalars(select(model).where(model.tenant_id == tenant)))


async def _tick(tenant):
    with tenant_scope(tenant):
        await task_trigger_service.tick(tenant, datetime.now(timezone.utc))


async def _connect_disk(j):
    await create_yandex_connection(
        tenant_id=j.tenants[0].id,
        actor_id=j.user.id,
        label="Contracts",
        root="/contracts",
        oauth_token="synthetic-token",
        folder_verified=True,
    )
    return (await eligible_sources("documents"))["sources"][0]["disk_key"]


async def test_single_task_chat_request_to_receipt(journey):
    j = journey
    tenant = j.tenants[0].id
    with j.scope():
        key = await _connect_disk(j)
        async with async_session_maker() as db:
            identity = await task_service.action_actor(db, ActionType.UPDATE)
            plan, _ = await editor_plan(db, identity, FormData({**DRAFT, "disk_key": key}))
        await execution_plan_service.publish(j.local.id, j.local.version, json.dumps(plan))
        args = {"task_id": j.local.id, "expected_revision": 1, "request_key": "single-disk-review"}
        review = await j.chat(f"Запусти задачу №{j.local.id} сейчас.", tool="work_task_run", arguments=args)
        assert f"запустить задачу №{j.local.id} сейчас по версии плана №1" in review
        assert not await _rows(TaskRun, tenant) and not j.calls
        answer = await j.chat(_button(review), final="Проверка запрошена.")
        assert "запуск запрошен" in answer
    (run,) = await _rows(TaskRun, tenant)
    assert run.task_id == j.local.id and run.revision == 1 and not await _rows(TaskActivation, tenant)
    job = await JobManager.claim_job(run.job_id)
    assert job.task_run_id == run.id
    assert (await _execute_claimed(job))["status"] == "done"
    with j.scope():
        receipts = await call_tool("work_task_runs", {"task_id": run.task_id})
        assert [(row["run_id"], row["status"]) for row in receipts["items"]] == [(run.id, "done")]
        data = await task_run_service.results(run.id, include_provenance=True)
        assert len(data["provenance"]["files"]) == 1
    assert j.calls == ["disk.list_folder"] and not await _rows(TaskActivation, tenant)


async def _publish_in_browser(page, j, task, key):
    url = f"{ROOT}/web/tasks/{task.id}/automation"
    assert (await page.goto(url, wait_until="networkidle")).status == 200
    await page.locator("[data-crm-task-choice]").click()
    await page.locator('[data-task-step="type"] [data-task-next]').click()
    crm = page.locator('[data-task-step="crm"]')
    await crm.locator("#task-crm-entity-trigger").click()
    await page.locator('#task-crm-entity-popover [data-popover-option="deal"]').click()
    await crm.locator(f'[name=crm_connection_ids][value="{j.portal}"]').press("Space")
    await crm.locator("[name=crm_deal_files]").press("Space")
    await crm.locator("[data-task-next]").click()
    layer = page.locator("[data-folder-layer]")
    folder = layer.locator(f'[name=disk_key][value="{key}"]')
    await folder.press("Space")
    dialog = page.locator("#folder-selection-dialog")
    await dialog.locator("[data-fs-label]").filter(has_text="contracts").click()
    await dialog.locator("[data-fs-apply]").click()
    await expect(folder).to_be_checked()
    assert j.listed == ["disk:/contracts"]
    await layer.locator("[name=disk_limit]").fill("10")
    await layer.locator("[data-task-next]").click()
    async with page.expect_response(lambda r: r.url == url and r.request.method == "POST") as publish:
        await page.locator('[data-task-step="schedule"] button[value="publish"]').click()
    response = await publish.value
    assert response.status == 200
    fields = parse_qs(response.request.post_data)
    assert fields["crm_connection_ids"] == [str(j.portal)] and fields["disk_key"] == [key]
    assert fields["crm_entity_kind"] == ["deal"] and fields["intent"] == ["publish"]
    await page.wait_for_load_state("networkidle")
    assert (await execution_plan_service.get_reference(task.id)).revision == 1


async def _launch_in_browser(page, j, task, args):
    url = f"{ROOT}/web/tasks/{task.id}?tab=agent"
    assert (await page.goto(url, wait_until="networkidle")).status == 200
    frame = page.frame_locator("[data-hub-agent-frame]")
    composer = frame.locator("#chat-message-input")
    j.request_tool("task_launch_confirm", args)
    await composer.fill("Включи запуск задачи.")
    await composer.press("Enter")
    confirm = frame.locator(".chat-quick-reply").filter(has_text="Да, подтверждаю")
    await expect(confirm).to_be_visible()
    button = await confirm.inner_text()
    assert not await _rows(TaskActivation, j.tenants[0].id)
    async with page.expect_response(lambda r: r.url == ROOT + "/web/chat" and r.request.method == "POST") as sent:
        await confirm.click()
    response = await sent.value
    assert response.status == 200
    fields = parse_qs(response.request.post_data)
    assert fields["conversation"] == [f"task:{task.id}"] and fields["text"] == [button]
    payload = await response.json()
    assert not payload["awaiting_confirmation"] and "подтверждён" in payload["messages"][-1]["content"].lower()
    return button


async def _prepare(j, page=None):
    tenant = j.tenants[0].id
    local = j.local
    single = await call_tool("task_launch_preview", {"task_id": local.id, "operation": "activate"})
    assert single["flow"] == "single_task" and "work_task_run" in single["single_task_guidance"]
    assert not single["ready_to_confirm"] and await read_draft(local.id) == DRAFT
    assert not await _rows(WorkspaceConnection, tenant)
    steps = [
        {"key": "local", "reuse_task_id": local.id, "title": local.title, "output": "Проверено вручную"},
        {"key": "approve", "title": "Согласовать проверку", "output": "Решение", "result_kind": "accepted"},
        {"key": "review", "title": "Сверить сделку", "output": "Сводка", "depends_on": ["local", "approve"]},
    ]
    review = await j.chat(
        "Создай связанные черновики без запуска.", tool="task_plan_drafts", arguments={"steps": steps}
    )
    assert "Сверить сделку" in review and "без запуска" in review.lower()
    assert len((await task_service.list())["items"]) == 1
    assert "создан" in (await j.chat(_button(review))).lower()
    await j.chat(_button(review))
    items = (await task_service.list())["items"]
    assert len(items) == 3 and all(item.visibility == "private" for item in items)
    approval = next(item for item in items if item.title == "Согласовать проверку")
    task = next(item for item in items if item.title == "Сверить сделку")
    proposal = await task_decision_service.propose(
        approval.id,
        expected_version=approval.version,
        reviewer_id=j.user.id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        reason="Согласовать сверку",
    )
    await dependency_service.apply(
        DependencyEdit(
            expected_versions={approval.id: approval.version, task.id: task.version},
            changes=[
                DependencyChange(
                    operation="edit",
                    predecessor_id=approval.id,
                    successor_id=task.id,
                    requires="accepted",
                    decision_id=int(proposal.split(":")[1]),
                )
            ],
        )
    )
    task = await task_service.get(task.id)
    await task_service.update(
        task.id, UpdateTask(expected_version=task.version, scope="occurrence", visibility="workspace")
    )
    task = await task_service.get(task.id)
    await task_service.set_participant(
        task.id,
        UpdateParticipation(
            expected_version=task.version,
            user_id=j.other_user.id,
            role="collaborator",
            enabled=True,
            can_run=False,
        ),
    )
    task = await task_service.get(task.id)
    await task_chat_service.ensure_task_conversation(task.id)
    assert not await _rows(WorkspaceConnection, tenant)
    j.portal = await _portal(j, "portal")
    key = await _connect_disk(j)
    async with async_session_maker() as db:
        identity = await task_service.action_actor(db, ActionType.UPDATE)
        values = {
            "task_type": "crm",
            "crm_select": "selected",
            "crm_connection_ids": str(j.portal),
            "crm_entity_kind": "deal",
            "crm_deal_files": "yes",
            "disk_key": key,
            "disk_limit": "10",
        }
        with pytest.raises(ValueError):
            await editor_plan(db, identity, FormData({**values, "crm_dry_run": "no"}))
        if page is None:
            plan, _ = await editor_plan(db, identity, FormData({**values, "crm_dry_run": "yes"}))
    if page is None:
        await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
    else:
        await _publish_in_browser(page, j, task, key)
    task = await task_service.get(task.id)
    args = {"task_id": task.id, "operation": "activate", "expected_version": task.version, "expected_revision": 1}
    await j.chat("Доступ к папке одобрен.", task, "task_launch_confirm", args, "Запуск отдельно.")
    session = await agent_sessions.get(channel="web", chat_id=task_chat_actor_id(j.user.id, task.id))
    assert "pending_confirmation" not in session.state
    assert not await _rows(TaskActivation, tenant) and not await _rows(TaskRun, tenant) and not j.calls
    return task, approval, proposal, args


async def _finish(j, page=None):
    tenant = j.tenants[0].id
    with j.scope():
        task, approval, proposal, args = await _prepare(j, page)
        preview = await call_tool("task_launch_preview", {"task_id": task.id, "operation": "activate"})
        assert preview["ready_to_confirm"] and preview["flow"] == "linked_activation"
        assert preview["revisions"]["task_version"] == task.version and preview["revisions"]["plan_revision"] == 1
        assert preview["revisions"]["plan_digest"] and not preview["cost"]["payer_required"]
        assert preview["effects"]["operations"] == ["crm.read", "disk.list_folder"] and preview["effects"]["read_only"]
        assert {(p["predecessor_id"], p["requires"]) for p in preview["inputs"]["prerequisites"]} == {
            (j.local.id, "success"),
            (approval.id, "accepted"),
        }
        assert any(item.get("path") == "/contracts" for item in preview["inputs"]["bindings"])
        if page is None:
            button = _button(await j.chat("Включи запуск задачи.", task, "task_launch_confirm", args))
            assert not await _rows(TaskActivation, tenant)
            assert "подтверждён" in (await j.chat(button, task)).lower()
        else:
            button = await _launch_in_browser(page, j, task, args)
        assert "не подходит" in (await j.chat(button, task)).lower()
        await asyncio.gather(*(task_service.complete(j.local.id, j.local.version) for _ in range(2)))
    await _tick(tenant)
    assert not await _rows(TaskRun, tenant) and not j.calls
    with j.scope():
        assert (await activation_service.status(task.id))["reason"] == "approval_pending"
        decision = await task_decision_service.preview(approval.id, proposal, outcome="accepted")
        await task_decision_service.decide(approval.id, confirmation=decision["confirmation"], reason="Проверено")
    await asyncio.gather(_tick(tenant), _tick(tenant))
    (run,) = await _rows(TaskRun, tenant)
    job = await JobManager.claim_job(run.job_id)
    assert job.task_run_id == run.id and run.task_id == task.id
    result = await _execute_claimed(job)
    assert result["status"] == "done" and result["result"]["coverage"] == "complete"
    await _tick(tenant)
    (saved,) = await _rows(TaskRun, tenant)
    assert (saved.id, saved.job_id, saved.status) == (run.id, run.job_id, "done")
    assert j.calls == ["crm.deal.list", "disk.list_folder"]
    with j.scope():
        data = await task_run_service.results(run.id, include_provenance=True)
        summary = data["crm"]["summary"]
        assert summary["written"] == 0 and summary["evidence"] == "fixture" and summary["connection_ids"] == [j.portal]
        assert len(data["provenance"]["files"]) == 1 and LOCAL_MARKER not in json.dumps(data)
    with tenant_scope(tenant), permission_scope(j.other_user, member_grants=workspace_grants("viewer")):
        denied = await call_tool("task_launch_preview", {"task_id": task.id, "operation": "activate"})
        assert denied["inputs"]["bindings_redacted"] and not denied["inputs"]["bindings"]
        assert not denied["ready_to_confirm"] and "/contracts" not in str(denied)
    return run


async def test_approved_deal_review_once(journey):
    await _finish(journey)


async def test_cancelled_local_stage_invalidates_confirmation(journey):
    j = journey
    with j.scope():
        task, _, _, args = await _prepare(j)
        button = _button(await j.chat("Включи запуск задачи.", task, "task_launch_confirm", args))
        await task_service.update(
            j.local.id, UpdateTask(expected_version=j.local.version, scope="occurrence", status="cancelled")
        )
        preview = await call_tool("task_launch_preview", {"task_id": task.id, "operation": "activate"})
        assert not preview["ready_to_confirm"] and any(
            b["code"] == "predecessor_cancelled" for b in preview["blockers"]
        )
        assert "не удалось подтвердить" in (await j.chat(button, task)).lower()
    tenant = j.tenants[0].id
    await _tick(tenant)
    assert not await _rows(TaskActivation, tenant) and not await _rows(TaskRun, tenant) and not j.calls


@pytest.mark.parametrize("width", [390, 1366])
async def test_browser_device_recovery_to_deal_receipt(journey, width):
    j = journey
    if not os.getenv("ALPINE_JS") or not os.getenv("MARKED_JS"):
        pytest.skip("Provide pinned Alpine 3.14.1 and Marked 4.3.0")
    assets = {
        "https://cdn.jsdelivr.net/npm/alpinejs@3.14.1/dist/cdn.min.js": Path(os.environ["ALPINE_JS"]).read_bytes(),
        "https://cdn.jsdelivr.net/npm/marked@4.3.0/marked.min.js": Path(os.environ["MARKED_JS"]).read_bytes(),
    }
    tenant = j.tenants[0].id
    writes = []
    app = create_application()
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ROOT, follow_redirects=True) as client,
        async_playwright() as driver,
    ):
        client.cookies.set("session", session_cookie(j.user, tenant), domain="testserver.local")

        async def serve(route):
            request = route.request
            if request.url in assets:
                await route.fulfill(
                    body=assets[request.url],
                    content_type="application/javascript",
                    headers={"access-control-allow-origin": "*"},
                )
                return
            if not request.url.startswith(ROOT + "/"):
                await route.abort()
                return
            path = urlsplit(request.url).path
            assert LOCAL_MARKER not in request.url and LOCAL_MARKER not in (request.post_data or "")
            if request.method == "POST" and path.startswith("/web/browser-folders/"):
                writes.append((path, request.post_data))
            response = await client.request(
                request.method,
                request.url,
                content=request.post_data_buffer or b"",
                headers={
                    k: v
                    for k, v in request.headers.items()
                    if k
                    in {
                        "accept",
                        "content-type",
                        "origin",
                        "referer",
                        "x-requested-with",
                        "x-app-user",
                        "x-app-workspace",
                    }
                },
            )
            await route.fulfill(
                status=response.status_code,
                body=response.content,
                headers={
                    k: v
                    for k, v in response.headers.items()
                    if k in {"content-type", "content-security-policy", "cache-control", "referrer-policy"}
                },
            )

        browser = await driver.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = None
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 844}, is_mobile=width < 600, has_touch=width < 600
            )
            page.set_default_timeout(12000)
            await page.add_init_script(PICKER)
            await page.route("**/*", serve)
            card = f"{ROOT}/web/tasks/{j.local.id}"
            assert (await page.goto(card + "?edit=1", wait_until="networkidle")).status == 200
            title = page.locator("#task-edit-name")
            await title.fill("Несохранённая проверка")
            launch = page.locator(f'[data-browser-task="{j.local.id}"][data-browser-folder=""]')
            await launch.click()
            choose = page.locator("[data-bf=choose]")
            await page.evaluate(
                """() => {
                window.picker = window.showDirectoryPicker;
                window.showDirectoryPicker = () => {throw new DOMException("Cancel", "AbortError")};
            }"""
            )
            await choose.click()
            await page.keyboard.press("Escape")
            await expect(title).to_have_value("Несохранённая проверка")
            await expect(launch).to_be_focused()
            assert not writes
            await launch.click()
            await page.evaluate(
                """async marker => {
                window.showDirectoryPicker = window.picker;
                await write(marker + "-1.txt", marker + " A");
                await write(marker + "-2.txt", marker + " B");
                for await (const name of (await navigator.storage.getDirectory()).keys()) window.hold = name;
            }""",
                LOCAL_MARKER,
            )
            await choose.click()
            await expect(page.locator("html")).to_have_attribute("data-held", "true")
            held = await page.evaluate("window.hold")
            await page.evaluate("window.dispatchEvent(new Event('offline'))")
            await expect(page.locator("[data-bf=progress]")).to_contain_text("Приостановлено")
            await page.evaluate("window.release(); window.dispatchEvent(new Event('online'))")
            await page.keyboard.press("Escape")
            await expect(title).to_have_value("Несохранённая проверка")
            banner = page.locator("[data-browser-pauses]")
            await expect(banner).to_contain_text("Обработано файлов: 1")
            # Let the final status/notification requests finish before navigating away.
            await page.wait_for_load_state("networkidle")
            assert (await page.goto(ROOT + "/web/", wait_until="networkidle")).status == 200
            await expect(banner).to_contain_text(f"Задача №{j.local.id}")
            await banner.get_by_role("button", name="Открыть папку").click()
            resume = page.locator("[data-bf=scan]")
            await expect(resume).to_have_text("Продолжить")
            assert await page.evaluate("window.reads") == []
            await resume.click()
            await expect(page.locator("[data-bf=progress]")).to_contain_text("Индекс готов")
            assert await page.evaluate("window.reads") == [held]
            await page.keyboard.press("Escape")
            await expect(banner).to_be_hidden()
            assert [path.split("/")[-1] for path, _ in writes] == ["start", "pause", "start", "complete"]
            assert len({parse_qs(body)["folder_id"][0] for _, body in writes}) == 1
            path, body = writes[-1]
            assert parse_qs(body)["task_id"] == [str(j.local.id)]
            replay = await client.post(
                path, content=body, headers={"content-type": "application/x-www-form-urlencoded"}
            )
            assert replay.status_code == 409
            status = await client.get(f"/web/browser-folders/status?task_id={j.local.id}")
            (item,) = status.json()["items"]
            assert item["state"] == "complete" and item["processed"] == 2
            assert not await _rows(TaskRun, tenant)
            run = await _finish(j, page)
            assert (
                await page.goto(f"{ROOT}/web/tasks/{run.task_id}?tab=manage", wait_until="networkidle")
            ).status == 200
            receipt = page.locator(f"#run-{run.id}")
            await expect(receipt).to_be_visible()
            await expect(receipt).to_have_attribute("data-run-state", "done")
            await expect(page.locator(".task-run-history .task-run-card")).to_have_count(1)
            url = f"/web/tasks/{run.task_id}/results?run_id={run.id}"
            await expect(receipt.locator("[data-task-run-view-result]")).to_have_attribute("href", url)
            result = await page.goto(ROOT + url, wait_until="networkidle")
            assert result.status == 200 and "no-store" in result.headers["cache-control"]
            review = page.locator(f'[data-deal-review="{run.id}"]')
            await expect(review).to_be_visible()
            await expect(review).to_contain_text("Сделка №21")
            await expect(review).to_contain_text("deal-21.pdf")
            assert LOCAL_MARKER not in await page.content()
            for actor, scope in [(j.user, j.tenants[1].id), (j.other_user, tenant)]:
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ROOT) as other:
                    other.cookies.set("session", session_cookie(actor, scope), domain="testserver.local")
                    denied = await other.get(url)
                    assert denied.status_code in (403, 404)
                    assert "deal-21.pdf" not in denied.text and "/contracts" not in denied.text
        finally:
            # Finish ASGI callbacks (including the private inbox poll) before destroying the page.
            try:
                if page is not None:
                    await page.unroute_all(behavior="wait")
            finally:
                await browser.close()
