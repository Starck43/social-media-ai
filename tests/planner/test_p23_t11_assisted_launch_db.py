"""Real PostgreSQL end-to-end tests for P23-T11 assisted resource handoff and T09 launch confirmation.

Verifies both main web chat and task card chat:
- missing required source -> T08 recovery handoff preserving draft, zero self-grants, zero launch on grant approval;
- separate preview of exact revisions, inputs, effects, cost, and blockers;
- one-use replay-protected T09 confirmation, cancellation, pause & resume (retry);
- rejection of wrong anchors, revoked access, changed revisions, and unsupported operations;
- preservation of the existing single-task flow.
"""

import asyncio
import json
from copy import deepcopy

import pytest
from sqlalchemy import func, select, text, update
from starlette.datastructures import FormData

from app.agent import runtime
from app.agent.quick_replies import split_quick_replies
from app.agent.tools import ToolConfirmationRequiredError, ToolError, call_tool
from app.agent.toolset.assisted_launch import prepare_launch_confirmation, task_launch_confirm, task_resource_handoff
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import PermissionDeniedError, permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.models import AgentMessage, Tenant, TenantUser, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers.agent_session_manager import agent_sessions
from app.models.managers.workspace_connection_manager import workspace_connections
from app.models.planner import TaskRun
from app.models.planner.task_run import TaskActivation
from app.services.file_workspace.connections import create_yandex_connection
from app.services.planner.canonical_tasks import CreateTask, UpdateParticipation, UpdateTask, task_service
from app.services.planner.dependencies import DependencyChange, DependencyEdit, dependency_service
from app.services.planner.tasks import PlannerConflict
from app.services.task_chat import task_chat_service
from app.services.task_editor_drafts import read_draft, save_draft
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_prerequisites import activation_service
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.utils.crypto import encrypt_secret
from app.web.task_editor import editor_plan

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


async def test_shared_task_viewer_and_collaborator_never_see_owner_path_or_resource_id(workspace, monkeypatch):
    """Finding 1: viewer and collaborators on a shared task never receive owner path or resource_id."""
    tenant_id = workspace.tenants[0].id
    secret_path = "/secret-owner-contracts-991"
    with workspace.scope():
        conn = await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Owner Secret Disk",
            root=secret_path,
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        conn_id = conn["id"]
        binding = (await eligible_sources("documents"))["sources"][0]["binding"]
        pred = await task_service.create(CreateTask(title="Предшественник", visibility="workspace"))
        shared = await task_service.create(CreateTask(title="Общая связанная задача", visibility="workspace"))
        shared = await _link(pred, shared)
        await execution_plan_service.publish(shared.id, shared.version, json.dumps(_disk_plan(binding, max_items=10)))
        shared = await task_service.get(shared.id)

        # Grant other_user viewer role with ai_chat_enabled=True first.
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.other_user.id)
                .values(role_id=workspace.viewer_role, ai_chat_enabled=True)
            )

    async def _run_chat_preview(actor, *, expected_reply: str):
        scripted = [
            {
                "tool_calls": [
                    {
                        "id": "call-shared-preview",
                        "name": "task_launch_preview",
                        "arguments": {"task_id": shared.id, "operation": "activate"},
                    }
                ]
            },
            {"content": expected_reply},
        ]

        async def fake_chat(messages, specs, *, budget=None):
            assert scripted
            return scripted.pop(0)

        monkeypatch.setattr(runtime, "_chat", fake_chat)
        reply = await runtime.handle_web_message(
            "Проверь готовность запуска этой задачи.",
            tenant_id=tenant_id,
            user_id=actor.id,
        )
        assert expected_reply in reply
        session = await agent_sessions.get(channel="web", chat_id=str(actor.id))
        async with async_session_maker() as db:
            rows = list(
                await db.scalars(
                    select(AgentMessage)
                    .where(AgentMessage.tenant_id == tenant_id, AgentMessage.session_id == session.id)
                    .order_by(AgentMessage.id)
                )
            )
        tool_contents = "\n".join(row.content or "" for row in rows if row.role == "tool")
        assert tool_contents
        assert secret_path not in tool_contents
        assert f'"resource_id": {conn_id}' not in tool_contents
        assert f'"resource_id":{conn_id}' not in tool_contents
        assert "Owner Secret Disk" not in tool_contents
        return tool_contents

    # 1) Separate viewer (run_denied): zero owner path / resource_id / handoff in direct call and model transcript.
    with tenant_scope(tenant_id), permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
        viewer_preview = await call_tool("task_launch_preview", {"task_id": shared.id, "operation": "activate"})
        assert viewer_preview["ready_to_confirm"] is False
        assert any(b["code"] == "run_denied" for b in viewer_preview["blockers"])
        assert viewer_preview["inputs"]["bindings"] == []
        assert viewer_preview["inputs"]["bindings_redacted"] is True
        assert viewer_preview["resource_handoff"] is None
        dumped_viewer = json.dumps(viewer_preview, ensure_ascii=False)
        assert secret_path not in dumped_viewer
        assert f'"resource_id": {conn_id}' not in dumped_viewer

        with pytest.raises(PermissionDeniedError):
            await call_tool("task_resource_handoff", {"task_id": shared.id, "operation": "disk.list_folder"})

        await _run_chat_preview(workspace.other_user, expected_reply="Нет права запуска.")

    # 2) Collaborator without can_run (editor role, can_run=False): zero owner path / resource_id / handoff.
    with workspace.scope():
        async with async_session_maker() as db:
            editor_role = await db.scalar(
                select(TenantUser.role_id).where(
                    TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id
                )
            )
        async with async_session_maker() as db, db.begin():
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.other_user.id)
                .values(role_id=editor_role, ai_chat_enabled=True)
            )
        shared = await task_service.get(shared.id)
        await task_service.set_participant(
            shared.id,
            UpdateParticipation(
                expected_version=shared.version,
                user_id=workspace.other_user.id,
                role="collaborator",
                enabled=True,
                can_run=False,
                can_edit_queries=False,
            ),
        )
        shared = await task_service.get(shared.id)

    with tenant_scope(tenant_id), permission_scope(workspace.other_user, member_grants=workspace_grants("owner")):
        collab_denied_preview = await call_tool("task_launch_preview", {"task_id": shared.id, "operation": "activate"})
        assert collab_denied_preview["ready_to_confirm"] is False
        assert any(b["code"] == "run_denied" for b in collab_denied_preview["blockers"])
        assert collab_denied_preview["inputs"]["bindings"] == []
        assert collab_denied_preview["resource_handoff"] is None
        assert secret_path not in json.dumps(collab_denied_preview, ensure_ascii=False)
        assert f'"resource_id": {conn_id}' not in json.dumps(collab_denied_preview, ensure_ascii=False)

        with pytest.raises(ToolError, match="Only the task owner"):
            await call_tool("task_resource_handoff", {"task_id": shared.id, "operation": "disk.list_folder"})
        collab_handoff = await task_resource_handoff(task_id=shared.id, operation="disk.list_folder")
        assert collab_handoff["code"] == "task_update_denied" and collab_handoff["handoff"] is None
        assert secret_path not in json.dumps(collab_handoff, ensure_ascii=False)
        assert f'"resource_id": {conn_id}' not in json.dumps(collab_handoff, ensure_ascii=False)

        await _run_chat_preview(workspace.other_user, expected_reply="Право запуска не выдано.")

    # 3) Collaborator WITH can_run=True: still never sees owner's path or resource_id in preview or review.
    with workspace.scope():
        shared = await task_service.get(shared.id)
        await task_service.set_participant(
            shared.id,
            UpdateParticipation(
                expected_version=shared.version,
                user_id=workspace.other_user.id,
                role="collaborator",
                enabled=True,
                can_run=True,
                can_edit_queries=False,
            ),
        )
        shared = await task_service.get(shared.id)

    with tenant_scope(tenant_id), permission_scope(workspace.other_user, member_grants=workspace_grants("owner")):
        collab_run_preview = await call_tool("task_launch_preview", {"task_id": shared.id, "operation": "activate"})
        # Owner-private disk connection cannot be resolved by a collaborator; fails closed without leaking owner path/id.
        assert collab_run_preview["ready_to_confirm"] is False
        assert any(b["code"] == "resource_unavailable" for b in collab_run_preview["blockers"])
        assert collab_run_preview["inputs"]["bindings"] == []
        assert collab_run_preview["inputs"]["bindings_redacted"] is True
        assert collab_run_preview["resource_handoff"] is None
        dumped_run = json.dumps(collab_run_preview, ensure_ascii=False)
        assert secret_path not in dumped_run
        assert f'"resource_id": {conn_id}' not in dumped_run
        assert collab_run_preview["effects"]["operations"] == ["disk.list_folder"]

        await _run_chat_preview(workspace.other_user, expected_reply="Источник владельца недоступен соисполнителю.")


@pytest.mark.parametrize("card", [False, True])
async def test_grant_only_turn_blocks_activate_and_retry_across_multiple_iterations_until_explicit_request(
    workspace, monkeypatch, card
):
    """Finding 3: unusual grant phrasing and post-handoff turns never stage activate/retry across iterations."""
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Disk Grant Guard",
            root="/grant-guard",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        binding = (await eligible_sources("documents"))["sources"][0]["binding"]
        pred = await task_service.create(CreateTask(title="Предшественник"))
        succ = await task_service.create(CreateTask(title="Связанная задача"))
        succ = await _link(pred, succ)
        await execution_plan_service.publish(succ.id, succ.version, json.dumps(_disk_plan(binding, max_items=15)))
        succ = await task_service.get(succ.id)

        send, state, _ = await _chat_harness(workspace, card=card, task=succ, monkeypatch=monkeypatch)

        # Turn 1: unusual grant phrasing + 4 model iterations trying preview -> activate -> retry -> reply.
        grant_reply = await send(
            "Готово, я подтвердил нужную папку в окне Яндекса.",
            {
                "tool_calls": [
                    {
                        "id": "it-1-prev",
                        "name": "task_launch_preview",
                        "arguments": {"task_id": succ.id, "operation": "activate"},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "it-2-act",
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
            {
                "tool_calls": [
                    {
                        "id": "it-3-ret",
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
            {"content": "Папка учтена. Для запуска попросите отдельно."},
        )
        assert "Для запуска попросите отдельно" in grant_reply
        assert "pending_confirmation" not in await state()
        assert (await _counts(tenant_id))["activations"] == 0

        # Turn 2: handoff on iteration 1 latches no_launch for later iterations even with launch wording.
        handoff_then_launch = await send(
            "Открой подключение папки и запусти задачу.",
            {
                "tool_calls": [
                    {
                        "id": "it-h1",
                        "name": "task_resource_handoff",
                        "arguments": {"task_id": succ.id, "operation": "disk.list_folder"},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "it-h2",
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
            {"content": "Сначала завершите подключение, затем запросите запуск отдельно."},
        )
        assert "запросите запуск отдельно" in handoff_then_launch
        assert "pending_confirmation" not in await state()
        assert (await _counts(tenant_id))["activations"] == 0

        # Turn 3: separate explicit affirmative request previews, stages once, confirms once, and blocks replay.
        staged = await send(
            "Теперь включи запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "it-ok-1",
                        "name": "task_launch_preview",
                        "arguments": {"task_id": succ.id, "operation": "activate"},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "id": "it-ok-2",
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
        receipt = await send(btn)
        assert "подтверждён" in receipt.lower()
        assert "не подходит" in (await send(btn)).lower()
        assert (await _counts(tenant_id))["activations"] == 1


@pytest.mark.parametrize("card", [False, True])
async def test_cancelled_predecessor_blocks_preview_staging_and_confirmation(workspace, monkeypatch, card):
    """Finding 4: predecessor_cancelled is surfaced as a blocker in preview and blocks staging/confirmation."""
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Disk Cancel Pred",
            root="/cancel-pred",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        binding = (await eligible_sources("documents"))["sources"][0]["binding"]

        # Case A: predecessor cancelled BEFORE preview and staging.
        pred_a = await task_service.create(CreateTask(title="Отменённый предшественник A"))
        succ_a = await task_service.create(CreateTask(title="Зависимая задача A"))
        succ_a = await _link(pred_a, succ_a)
        await execution_plan_service.publish(succ_a.id, succ_a.version, json.dumps(_disk_plan(binding, max_items=10)))
        succ_a = await task_service.get(succ_a.id)
        pred_a = await task_service.get(pred_a.id)
        await task_service.update(
            pred_a.id, UpdateTask(expected_version=pred_a.version, scope="occurrence", status="cancelled")
        )

        preview_a = await call_tool("task_launch_preview", {"task_id": succ_a.id, "operation": "activate"})
        assert preview_a["revisions"]["assessment_reason"] == "predecessor_cancelled"
        assert preview_a["ready_to_confirm"] is False
        assert any(b["code"] == "predecessor_cancelled" for b in preview_a["blockers"])

        send_a, state_a, _ = await _chat_harness(workspace, card=card, task=succ_a, monkeypatch=monkeypatch)
        refused_a = await send_a(
            "Включи запуск задачи.",
            {
                "tool_calls": [
                    {
                        "id": "call-cancel-pred-a",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ_a.id,
                            "operation": "activate",
                            "expected_version": succ_a.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        assert "предыдущая задача отменена" in refused_a.lower()
        assert "pending_confirmation" not in await state_a()
        assert (await _counts(tenant_id))["activations"] == 0

        # Case B: predecessor cancelled AFTER staging, BEFORE user clicks confirm -> fails closed.
        pred_b = await task_service.create(CreateTask(title="Предшественник B"))
        succ_b = await task_service.create(CreateTask(title="Зависимая задача B"))
        succ_b = await _link(pred_b, succ_b)
        await execution_plan_service.publish(succ_b.id, succ_b.version, json.dumps(_disk_plan(binding, max_items=10)))
        succ_b = await task_service.get(succ_b.id)
        send_b, state_b, _ = await _chat_harness(workspace, card=card, task=succ_b, monkeypatch=monkeypatch)
        staged_b = await send_b(
            "Включи запуск задачи B.",
            {
                "tool_calls": [
                    {
                        "id": "call-cancel-pred-b",
                        "name": "task_launch_confirm",
                        "arguments": {
                            "task_id": succ_b.id,
                            "operation": "activate",
                            "expected_version": succ_b.version,
                            "expected_revision": 1,
                        },
                    }
                ]
            },
        )
        btn_b = _confirm_button(staged_b)
        pred_b = await task_service.get(pred_b.id)
        await task_service.update(
            pred_b.id, UpdateTask(expected_version=pred_b.version, scope="occurrence", status="cancelled")
        )
        failed_b = await send_b(btn_b)
        assert "не удалось подтвердить" in failed_b.lower()
        assert "pending_confirmation" not in await state_b()
        assert (await _counts(tenant_id))["activations"] == 0


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_confirmation_and_cancellation_serialize_on_workspace_lock(workspace, cancel_first):
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Lock fixture",
            root="/lock",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        binding = (await eligible_sources("documents"))["sources"][0]["binding"]
        pred = await task_service.create(CreateTask(title="Predecessor"))
        succ = await _link(pred, await task_service.create(CreateTask(title="Successor")))
        ref = await execution_plan_service.publish(succ.id, succ.version, json.dumps(_disk_plan(binding)))
        review = await prepare_launch_confirmation(
            task_id=succ.id, operation="activate", expected_version=ref.task_version, expected_revision=ref.revision
        )
        pred = await task_service.get(pred.id)

        async def cancel():
            return await task_service.update(
                pred.id, UpdateTask(expected_version=pred.version, scope="occurrence", status="cancelled")
            )

        async def confirm():
            return await task_launch_confirm(**review)

        # Queue both writers behind the same tenant row. The second can be blocked
        # by the first waiter, so follow the chain instead of sleeping for a race.
        waiting = text(
            """
            WITH RECURSIVE queue(pid) AS (
                SELECT pg_backend_pid()
                UNION
                SELECT l.pid FROM pg_locks l JOIN queue q ON q.pid = ANY(pg_blocking_pids(l.pid))
                WHERE NOT l.granted
            )
            SELECT count(*) - 1 FROM queue
            """
        )
        workers = {}
        try:
            async with async_session_maker() as gate, gate.begin():
                await gate.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
                for action in ((cancel, confirm) if cancel_first else (confirm, cancel)):
                    workers[action] = asyncio.create_task(action())
                    async with asyncio.timeout(10):
                        while await gate.scalar(waiting) < len(workers):
                            assert not workers[action].done()
                            await asyncio.sleep(0.01)
            async with asyncio.timeout(15):
                assert (await workers[cancel]).status == "cancelled"
                if cancel_first:
                    with pytest.raises(PlannerConflict, match="predecessor_cancelled"):
                        await workers[confirm]
                    assert (await _counts(tenant_id))["activations"] == 0
                else:
                    assert (await workers[confirm])["reason"] == "prerequisite_pending"
                    assert (await _counts(tenant_id))["activations"] == 1
                assert (await _counts(tenant_id))["runs"] == 0
        finally:
            for worker in workers.values():
                worker.cancel()
            await asyncio.gather(*workers.values(), return_exceptions=True)


async def test_combined_deal_plan_revoked_folder_does_not_blame_healthy_crm(workspace, monkeypatch):
    monkeypatch.setenv("CRM_READ_RELEASED", "1")
    monkeypatch.setenv("CRM_READ_FIXTURE_ONLY", "1")
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            portal = WorkspaceConnection(
                tenant_id=tenant_id,
                owner_user_id=workspace.user.id,
                platform="bitrix24",
                provider_id="bitrix24",
                auth_method="oauth2",
                schema_version=CATALOG_VERSION,
                label="Healthy portal",
                account_key="portal.example.invalid",
                config={},
                state="verified",
                is_active=True,
            )
            session.add(portal)
            await session.flush()
            session.add(WorkspaceConnectionSecret(connection_id=portal.id, secret_encrypted=encrypt_secret("fixture")))
        folder = await create_yandex_connection(
            tenant_id=tenant_id,
            actor_id=workspace.user.id,
            label="Deal documents",
            root="/deals",
            oauth_token="synthetic-token",
            folder_verified=True,
        )
        key = (await eligible_sources("documents"))["sources"][0]["disk_key"]
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await editor_plan(
                session,
                identity,
                FormData(
                    {
                        "task_type": "crm",
                        "crm_select": "selected",
                        "crm_connection_ids": str(portal.id),
                        "crm_entity_kind": "deal",
                        "crm_deal_files": "yes",
                        "disk_key": key,
                        "disk_limit": "10",
                        "crm_dry_run": "yes",
                    }
                ),
            )
        assert [step["operation"] for step in plan["steps"]] == ["crm.read", "disk.list_folder"]
        task = await task_service.create(CreateTask(title="Deal review"))
        await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        await workspace_connections.disable(tenant_id=tenant_id, actor_id=workspace.user.id, connection_id=folder["id"])
        discovery = await task_resource_handoff(task_id=task.id)
        assert discovery["readiness"] == "resource_unavailable"
        preview = await call_tool("task_launch_preview", {"task_id": task.id, "operation": "activate"})
        assert any(blocker["code"] == "resource_unavailable" for blocker in preview["blockers"])
        for handoff in (discovery["handoff"], preview["resource_handoff"]):
            assert handoff.get("operation") is None
            assert handoff["recovery_url"] == f"/web/tasks/{task.id}/automation"
            assert handoff["preserves_draft"] and not handoff["grants_access"] and not handoff["launches_task"]
            assert "CRM" not in handoff["markdown_link"]
