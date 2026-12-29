"""Real PostgreSQL end-to-end tests for P23-T11 assisted resource handoff and T09 launch confirmation.

Verifies both main web chat and task card chat:
- missing required source -> T08 recovery handoff preserving draft, zero self-grants, zero launch on grant approval;
- separate preview of exact revisions, inputs, effects, cost, and blockers;
- one-use replay-protected T09 confirmation, cancellation, pause & resume (retry);
- rejection of wrong anchors, revoked access, changed revisions, and unsupported operations;
- preservation of the existing single-task flow.
"""

import json
from copy import deepcopy

import pytest
from sqlalchemy import func, select, update

from app.agent import runtime
from app.agent.quick_replies import split_quick_replies
from app.agent.tools import ToolConfirmationRequiredError, call_tool
from app.core.database import async_session_maker
from app.models import TenantUser, WorkspaceConnection
from app.models.managers.agent_session_manager import agent_sessions
from app.models.managers.workspace_connection_manager import workspace_connections
from app.models.planner import TaskRun
from app.models.planner.task_run import TaskActivation
from app.services.file_workspace.connections import create_yandex_connection
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.task_chat import task_chat_service
from app.services.task_editor_drafts import read_draft, save_draft
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_prerequisites import activation_service
from app.services.task_source_eligibility import eligible_sources

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


def _disk_plan(binding: dict, *, max_items: int = 50) -> dict:
    return {
        "version": 1,
        "bindings": [{"name": "docs", **binding}],
        "steps": [
            {
                "name": "list_docs",
                "operation": "disk.list_folder",
                "bindings": ["docs"],
                "parameters": {"max_items": max_items},
            }
        ],
        "trigger": {"type": "once"},
    }


async def _link(predecessor, successor, requires="success"):
    await dependency_service.apply(
        DependencyEdit(
            expected_versions={predecessor.id: predecessor.version, successor.id: successor.version},
            changes=[
                DependencyChange(
                    operation="add",
                    predecessor_id=predecessor.id,
                    successor_id=successor.id,
                    requires=requires,
                )
            ],
        )
    )
    return await task_service.get(successor.id)


async def _chat_harness(workspace, *, card: bool, task, monkeypatch):
    uid = workspace.user.id
    if card:
        await task_chat_service.ensure_task_conversation(task.id)
    selector = f"task:{task.id}:{uid}" if card else None
    scripted: list[dict] = []
    seen_tools: list[set[str]] = []

    async def fake_chat(messages, specs, *, budget=None):
        seen_tools.append({schema["function"]["name"] for schema in specs})
        assert scripted, f"Unexpected extra model call with last message: {messages[-1]}"
        return scripted.pop(0)

    monkeypatch.setattr(runtime, "_chat", fake_chat)

    async def send(text: str, *responses: dict):
        for resp in responses:
            scripted.append(deepcopy(resp))
        return await runtime.handle_web_message(
            text,
            tenant_id=workspace.tenants[0].id,
            user_id=uid,
            conversation_chat_id=selector,
        )

    async def session_state():
        row = await agent_sessions.get(channel="web", chat_id=selector or str(uid))
        return row.state if row is not None else {}

    return send, session_state, seen_tools


def _confirm_button(reply: str) -> str:
    _, options = split_quick_replies(reply)
    assert len(options) == 3 and options[1] == "Покажи данные" and options[2] == "Отмена"
    assert options[0].startswith("Да, подтверждаю:")
    return options[0]


async def _counts(tenant_id: int) -> dict[str, int]:
    async with async_session_maker() as db:
        return {
            "connections": await db.scalar(
                select(func.count()).select_from(WorkspaceConnection).where(WorkspaceConnection.tenant_id == tenant_id)
            ),
            "activations": await db.scalar(
                select(func.count()).select_from(TaskActivation).where(TaskActivation.tenant_id == tenant_id)
            ),
            "runs": await db.scalar(select(func.count()).select_from(TaskRun).where(TaskRun.tenant_id == tenant_id)),
        }


@pytest.mark.parametrize("card", [False, True])
async def test_missing_source_handoff_no_self_grant_no_launch_on_grant_then_resume_confirm_pause_retry_cancel(
    workspace, monkeypatch, card
):
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        pred = await task_service.create(CreateTask(title="Проверить договор"))
        succ = await task_service.create(CreateTask(title="Собрать файлы по договору"))
        succ = await _link(pred, succ)
        await save_draft(succ.id, succ.version, {"task_type": "documents", "disk_limit": "25"})

        send, state, _ = await _chat_harness(workspace, card=card, task=succ, monkeypatch=monkeypatch)

        # 1) Missing required source: explain + return T08 recovery handoff, preserve draft, zero grants/activations.
        handoff_reply = await send(
            "Чего не хватает для запуска? Открой подключение папки.",
            {
                "tool_calls": [
                    {
                        "id": "call-handoff-1",
                        "name": "task_resource_handoff",
                        "arguments": {"task_id": succ.id, "operation": "disk.list_folder"},
                    }
                ]
            },
            {
                "content": f"Не подключена папка диска. [Настроить папку диска](/web/tasks/{succ.id}/automation?step=documents)"
            },
        )
        assert f"/web/tasks/{succ.id}/automation?step=documents" in handoff_reply
        # Draft preserved, zero self-grants, zero activations/runs.
        assert await read_draft(succ.id) == {"task_type": "documents", "disk_limit": "25"}
        assert await _counts(tenant_id) == {"connections": 0, "activations": 0, "runs": 0}

        # Verify tool output contract directly as well (missing resource + T08 selector + zero grants).
        direct_handoff = await call_tool("task_resource_handoff", {"task_id": succ.id, "operation": "disk.list_folder"})
        assert direct_handoff["supported"] is True
        assert direct_handoff["grants_access"] is False and direct_handoff["launches_task"] is False
        assert direct_handoff["draft_preserved"] is True and direct_handoff["has_editor_draft"] is True
        assert direct_handoff["readiness"] == "missing_required_input"
        assert direct_handoff["missing_resources"][0]["resource_kind"] == "disk_folder"
        assert direct_handoff["handoff"]["recovery_url"] == f"/web/tasks/{succ.id}/automation?step=documents"
        assert direct_handoff["handoff"]["editor_control_selector"] == '[data-task-resource-open="disk.list_folder"]'

        # Launch preview while missing source reports explicit blockers and T08 handoff.
        blocked_preview = await call_tool("task_launch_preview", {"task_id": succ.id, "operation": "activate"})
        assert blocked_preview["flow"] == "linked_activation"
        assert blocked_preview["ready_to_confirm"] is False
        assert any(b["code"] == "missing_required_source" for b in blocked_preview["blockers"])
        assert blocked_preview["resource_handoff"]["recovery_url"] == f"/web/tasks/{succ.id}/automation?step=documents"

        # 2) User grants access via fixture provider & binds folder in T08.
        await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Fixture Disk",
            root="/contracts",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        choices = (await eligible_sources("documents"))["sources"]
        assert len(choices) == 1
        succ = await task_service.get(succ.id)
        plan = _disk_plan(choices[0]["binding"], max_items=25)
        await execution_plan_service.publish(succ.id, succ.version, json.dumps(plan))
        succ = await task_service.get(succ.id)

        # Grant approval message in chat MUST NOT trigger launch even if the model attempts task_launch_confirm!
        grant_reply = await send(
            "Доступ к папке одобрен.",
            {
                "tool_calls": [
                    {
                        "id": "call-rogue-launch",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
            {"content": "Доступ подтверждён. Запросите запуск отдельно."},
        )
        assert "Доступ подтверждён" in grant_reply
        assert "pending_confirmation" not in await state()
        assert (await _counts(tenant_id))["activations"] == 0 and (await _counts(tenant_id))["runs"] == 0

        # Also verify combining task_resource_handoff + task_launch_confirm in one batch blocks launch.
        await send(
            "Запусти задачу и открой подключение.",
            {
                "tool_calls": [
                    {
                        "id": "call-h-batch",
                        "name": "task_resource_handoff",
                        "arguments": {"task_id": succ.id, "operation": "disk.list_folder"},
                    },
                    {
                        "id": "call-l-batch",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    },
                ]
            },
            {"content": "Сначала проверьте подключение."},
        )
        assert "pending_confirmation" not in await state()
        assert (await _counts(tenant_id))["activations"] == 0

        # 3) Separate preview of exact revisions, inputs, effects, cost, and blockers.
        preview = await call_tool("task_launch_preview", {"task_id": succ.id, "operation": "activate"})
        assert preview["flow"] == "linked_activation"
        assert preview["ready_to_confirm"] is True
        assert preview["blockers"] == []
        assert preview["revisions"]["task_version"] == succ.version
        assert preview["revisions"]["plan_revision"] == 1
        assert preview["revisions"]["plan_digest"]
        assert preview["inputs"]["bindings"][0]["path"] == "/contracts"
        assert preview["inputs"]["prerequisites"][0]["predecessor_id"] == pred.id
        assert preview["effects"]["operations"] == ["disk.list_folder"]
        assert preview["effects"]["read_only"] is True
        assert preview["cost"]["payer_required"] is False

        # 4) Stage confirmation, test "Покажи данные" (no token leak), cancellation, then re-stage & confirm once.
        staged_1 = await send(
            "Включи запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-confirm-1",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        button_1 = _confirm_button(staged_1)
        assert f"v{succ.version}" in staged_1 and "r1" in staged_1 and "/contracts" in staged_1
        # Direct call without confirmed_dispatch_scope is refused.
        pending_args = (await state())["pending_confirmation"]["args"]
        with pytest.raises(ToolConfirmationRequiredError):
            await call_tool("task_launch_confirm", pending_args)
        # "Покажи данные" shows review without leaking signed T09 token.
        details = await send("Покажи данные")
        assert pending_args["review"]["confirmation"] not in details
        assert f"v{succ.version}" in details
        # Bare "да" does NOT bypass exact button code match.
        bare_yes = await send("да")
        assert "Подтвердите текущее предложение его кнопкой" in bare_yes
        assert (await _counts(tenant_id))["activations"] == 0
        # Cancel staged launch confirmation.
        assert await send("Отмена") == "Отменено."
        assert "pending_confirmation" not in await state()
        # Replaying cancelled button does NOT launch or reach model.
        stale_replay = await send(button_1)
        assert "не подходит" in stale_replay.lower()
        assert (await _counts(tenant_id))["activations"] == 0

        # Stage fresh confirmation and confirm once.
        staged_2 = await send(
            "Включи запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-confirm-2",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        button_2 = _confirm_button(staged_2)
        assert button_2 != button_1
        # Old button still rejected while new review is pending.
        old_during_new = await send(button_1)
        assert "Подтвердите текущее предложение его кнопкой" in old_during_new
        receipt = await send(button_2)
        assert "подтверждён" in receipt.lower()
        assert "pending_confirmation" not in await state()
        # Replay of consumed button is rejected with zero extra side effects.
        replayed = await send(button_2)
        assert "не подходит" in replayed.lower()
        async with async_session_maker() as db:
            act = await db.get(TaskActivation, (tenant_id, succ.id))
            assert act is not None and act.state == "waiting" and act.revision == 1

        # 5) Pause and resume (retry), then cancel active T09 activation.
        succ = await task_service.get(succ.id)
        pause_staged = await send(
            "Приостанови запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-pause",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "pause",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        pause_receipt = await send(_confirm_button(pause_staged))
        assert "приостановлено" in pause_receipt.lower()
        assert (await activation_service.status(succ.id))["reason"] == "paused"

        succ = await task_service.get(succ.id)
        retry_staged = await send(
            "Возобнови запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-retry",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "retry",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        retry_receipt = await send(_confirm_button(retry_staged))
        assert "возобновлён" in retry_receipt.lower()
        assert (await activation_service.status(succ.id))["reason"] == "prerequisite_pending"

        succ = await task_service.get(succ.id)
        cancel_staged = await send(
            "Отмени запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-cancel",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "cancel",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        cancel_receipt = await send(_confirm_button(cancel_staged))
        assert "отменён" in cancel_receipt.lower()
        assert (await activation_service.status(succ.id))["reason"] == "cancelled"


@pytest.mark.parametrize("card", [False, True])
async def test_changed_revision_revoked_access_wrong_anchors_and_single_task_preserved(workspace, monkeypatch, card):
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        conn = await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Disk A",
            root="/a",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        binding = (await eligible_sources("documents"))["sources"][0]["binding"]
        pred = await task_service.create(CreateTask(title="Предшественник"))
        succ = await task_service.create(CreateTask(title="Связанная задача"))
        succ = await _link(pred, succ)
        await execution_plan_service.publish(succ.id, succ.version, json.dumps(_disk_plan(binding, max_items=10)))
        succ = await task_service.get(succ.id)

        single = await task_service.create(CreateTask(title="Одиночная задача"))
        await execution_plan_service.publish(single.id, single.version, json.dumps(_disk_plan(binding, max_items=10)))
        single = await task_service.get(single.id)

        send, state, _ = await _chat_harness(workspace, card=card, task=succ, monkeypatch=monkeypatch)

        # Single-task flow preserved: preview identifies single_task and task_launch_confirm refuses to hijack it.
        single_preview = await call_tool("task_launch_preview", {"task_id": single.id, "operation": "activate"})
        assert single_preview["flow"] == "single_task" and single_preview["ready_to_confirm"] is False
        assert "work_task_run" in (single_preview["single_task_guidance"] or "")
        if not card:
            single_refused = await send(
                "Включи запуск одиночной задачи.",
                {
                    "tool_calls": [
                        {
                            "id": "call-single",
                            "name": "task_launch_confirm",
                            "arguments": {
                                "task_id": single.id,
                                "operation": "activate",
                                "expected_version": single.version,
                                "expected_revision": 1,
                            },
                        }
                    ]
                },
            )
            assert "одиночная задача" in single_refused.lower()
            assert "pending_confirmation" not in await state()

        # Wrong anchor in card chat is rejected before tool execution.
        if card:
            wrong_anchor = await send(
                "Включи запуск чужой задачи.",
                {
                    "tool_calls": [
                        {
                            "id": "call-wrong-anchor",
                            "name": "task_launch_confirm",
                            "arguments": {
                                "task_id": single.id,
                                "operation": "activate",
                                "expected_version": single.version,
                                "expected_revision": 1,
                            },
                        }
                    ]
                },
            )
            assert "нужной карточки" in wrong_anchor.lower()
            assert "pending_confirmation" not in await state()

        # Unsupported operation rejected cleanly.
        unsup = await call_tool("task_resource_handoff", {"task_id": succ.id, "operation": "erp.sync"})
        assert unsup["supported"] is False and unsup["handoff"] is None

        # Changed plan revision after staging -> confirmation fails closed, zero activation.
        staged = await send(
            "Включи запуск связанной задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-changed-rev",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        btn = _confirm_button(staged)
        # Publish revision 2 before user confirms revision 1!
        await execution_plan_service.publish(succ.id, succ.version, json.dumps(_disk_plan(binding, max_items=20)))
        succ = await task_service.get(succ.id)
        changed_reply = await send(btn)
        assert "не удалось подтвердить" in changed_reply.lower()
        assert (await _counts(tenant_id))["activations"] == 0

        # Revoked resource access after staging -> confirmation fails closed, zero activation.
        staged_rev2 = await send(
            "Включи запуск по ревизии 2.",
            {
                "tool_calls": [
                    {
                        "id": "call-revoke-disk",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 2,
                        },
                    }
                ]
            },
        )
        btn_rev2 = _confirm_button(staged_rev2)
        await workspace_connections.disable(tenant_id=tenant_id, actor_id=workspace.user.id, connection_id=conn["id"])
        revoked_disk_reply = await send(btn_rev2)
        assert "не удалось подтвердить" in revoked_disk_reply.lower()
        assert (await _counts(tenant_id))["activations"] == 0

        # Preview now shows resource_unavailable blocker + T08 recovery handoff.
        broken_preview = await call_tool("task_launch_preview", {"task_id": succ.id, "operation": "activate"})
        assert broken_preview["ready_to_confirm"] is False
        assert any(b["code"] == "resource_unavailable" for b in broken_preview["blockers"])
        assert broken_preview["resource_handoff"]["recovery_url"] == f"/web/tasks/{succ.id}/automation?step=documents"

        # Revoked membership access (viewer + ai_chat_enabled=False, then viewer + ai_chat_enabled=True) -> rejected.
        conn2 = await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Disk B",
            root="/b",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        assert conn2["id"] > 0
        binding2 = (await eligible_sources("documents"))["sources"][0]["binding"]
        await execution_plan_service.publish(succ.id, succ.version, json.dumps(_disk_plan(binding2, max_items=15)))
        succ = await task_service.get(succ.id)
        staged_rev3 = await send(
            "Включи запуск по ревизии 3.",
            {
                "tool_calls": [
                    {
                        "id": "call-revoke-chat",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 3,
                        },
                    }
                ]
            },
        )
        btn_rev3 = _confirm_button(staged_rev3)
        async with async_session_maker() as db:
            orig_role_id = await db.scalar(
                select(TenantUser.role_id).where(
                    TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id
                )
            )
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
                .values(role_id=workspace.viewer_role, ai_chat_enabled=False)
            )
        with pytest.raises(PermissionError, match="AI chat"):
            await send(btn_rev3)
        assert (await _counts(tenant_id))["activations"] == 0
        # Even with ai_chat_enabled=True as viewer, lost task write rights reject the staged confirmation.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
                .values(role_id=workspace.viewer_role, ai_chat_enabled=True)
            )
        denied_reply = await send(btn_rev3)
        assert "отклонено" in denied_reply.lower()
        assert "pending_confirmation" not in await state()
        assert (await _counts(tenant_id))["activations"] == 0
        # Restore owner role, re-stage, then bump task version -> stale confirmation fails closed.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
                .values(role_id=orig_role_id, ai_chat_enabled=True)
            )
        staged_ver = await send(
            "Включи запуск по ревизии 3 снова.",
            {
                "tool_calls": [
                    {
                        "id": "call-stale-ver",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ.id,
                            "operation": "activate",
                            "expected_version": succ.version,
                            "expected_revision": 3,
                        },
                    }
                ]
            },
        )
        btn_ver = _confirm_button(staged_ver)
        await task_service.update(
            succ.id, UpdateTask(expected_version=succ.version, scope="occurrence", title="Переименованная задача")
        )
        stale_ver_reply = await send(btn_ver)
        assert "не удалось подтвердить" in stale_ver_reply.lower()
        assert (await _counts(tenant_id))["activations"] == 0
