"""Exercise participant and query writes through both authenticated transports."""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.agent import runtime
from app.agent.confirmation import confirmed_dispatch_scope, pending_rejection
from app.agent.identity import memory_actor_scope, resolve_runtime_identity
from app.agent.tools import TOOL_REGISTRY, execute
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import TenantUser
from app.models.managers.agent_session_manager import agent_sessions
from app.models.planner import TaskParticipant, TaskRun, TaskTrigger
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.planner.canonical_tasks import task_service
from app.services.task_query_edit import editable_queries
from app.services.task_run_triggers import task_trigger_service
from cli.commands import work_tasks as cli

pytest_plugins = ("tests.planner.test_p22_t164_access",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _cli(tenant_id, actor, name, args, confirm):
    command = ["--tenant", str(tenant_id), "--user", str(actor)]
    common = [str(args["task_id"]), "--version", str(args["expected_version"])]
    if name == "work_task_set_participant":
        command += ["participant", *common, "--user-id", str(args["user_id"]), "--role", args["role"]]
        command += ["--enable" if args["enabled"] else "--disable"]
        if args.get("can_run"):
            command += ["--can-run"]
        if args.get("can_edit_queries"):
            command += ["--can-edit-queries"]
    else:
        command += ["queries", *common, "--step", args["step"]]
        for query in args["queries"]:
            command += ["--query", query]
    result = await asyncio.to_thread(CliRunner().invoke, cli.app, command, input="y\n" if confirm else "n\n")
    assert f'№{args["task_id"]}' in result.output, (result.output, result.exception)
    if not confirm:
        assert result.exit_code == 1
        return result.output
    # Click's test input echoes the answer before the JSON receipt.
    receipt = json.loads(result.stdout[result.stdout.index("{") :])
    assert result.exit_code == int("error" in receipt)
    return receipt


async def _agent(tenant_id, actor, name, args, confirm):
    with tenant_scope(tenant_id):
        identity = await resolve_runtime_identity(
            SimpleNamespace(tenant_id=tenant_id, user_id=str(actor), chat_id=str(actor), channel="web")
        )
        assert identity and identity.ai_chat_enabled
        session = await agent_sessions.get_or_create(channel="web", chat_id=f'task:{args["task_id"]}:{actor}')
        spec = TOOL_REGISTRY[name]
        wrong = {**args, "task_id": args["task_id"] + 1}
        refusal, stop = await runtime._dispatch_or_stage(session, name, wrong, "wrong", identity)
        assert stop and "карточки" in refusal and not runtime._pending_confirmation(session)
        preview, stop = await runtime._dispatch_or_stage(session, name, args, "change", identity)
        if not stop:
            assert not runtime._pending_confirmation(session)
            return json.loads(preview)
        pending = runtime._pending_confirmation(session)
        assert pending and pending["args"] == args and "подтверждение" in preview
        assert pending_rejection(pending, identity, session, spec) is None
        with (
            permission_scope(identity.user, member_grants=identity.member_grants, is_owner=identity.is_owner),
            memory_actor_scope(actor, identity.is_owner),
        ):
            assert json.loads(await execute(name, args))["code"] == "confirmation_required"
            assert await runtime._clear_pending(session, expected=pending)
            if not confirm:
                return preview
            with confirmed_dispatch_scope(identity, spec, pending["args"]):
                assert json.loads(await execute(name, wrong))["code"] == "confirmation_required"
                receipt = json.loads(await execute(name, args))
                assert json.loads(await execute(name, args))["code"] == "confirmation_required"
                return receipt


@pytest.mark.parametrize("send", [_cli, _agent])
async def test_reviewed_changes_enforce_grants_and_pause_without_execution(workspace, shared, send, monkeypatch):
    monkeypatch.setattr(cli, "_SCOPE", {})
    tenant_id, owner, guest = workspace.tenants[0].id, workspace.user.id, workspace.other_user.id
    async with async_session_maker() as db, db.begin():
        member = await db.scalar(select(TenantUser).filter_by(user_id=guest, tenant_id=tenant_id))
        member.ai_chat_enabled = True

    async def participant(actor, version, *, confirm=True, **rights):
        args = dict(
            task_id=shared.id, expected_version=version, role="collaborator", user_id=guest, enabled=True, **rights
        )
        return await send(tenant_id, actor, "work_task_set_participant", args, confirm)

    async def queries(version, *, confirm=True):
        args = dict(task_id=shared.id, expected_version=version, step="read_posts", queries=["two words", "second"])
        return await send(tenant_id, guest, "work_task_update_queries", args, confirm)

    preview = await participant(owner, shared.version, can_run=True, confirm=False)
    assert f"№{guest}" in preview and "запуск — да" in preview and "изменение запросов — нет" in preview
    key = (tenant_id, shared.id, guest, "collaborator")
    async with async_session_maker() as db:
        assert await db.get(TaskParticipant, key) is None
    viewer = await participant(owner, shared.version)
    assert viewer["id"] == shared.id and viewer["version"] == shared.version + 1
    version = viewer["version"]
    assert (await participant(guest, version, can_run=True))["code"] == "work_task_denied"
    assert (await participant(owner, shared.version, can_run=True))["code"] == "work_task_stale"
    assert (await queries(version))["code"] == "work_task_denied"
    async with async_session_maker() as db:
        member = await db.get(TaskParticipant, key)
        assert not member.can_run and not member.can_edit_queries

    editor = await participant(owner, version, can_edit_queries=True)
    with workspace.scope():
        trigger = await task_trigger_service.configure(
            shared.id, revision=1, expected_version=editor["version"], enabled=True
        )
    cursor = trigger.next_due_at - timedelta(days=2)
    async with async_session_maker() as db, db.begin():
        (await db.get(TaskTrigger, trigger.trigger_id)).search_from = cursor
    preview = await queries(trigger.task_version, confirm=False)
    assert all(item in preview for item in ("read_posts", "two words", "second", "расписание", "пауз"))
    assert "сбросит точку продолжения поиска" in preview
    assert (await queries(editor["version"]))["code"] == "work_task_stale"
    async with async_session_maker() as db:
        before = await db.get(TaskTrigger, trigger.trigger_id)
        assert before.enabled and before.revision == 1 and before.next_due_at is not None
        assert before.search_from == cursor

    changed = await queries(trigger.task_version)
    assert changed == {"task_id": shared.id, "revision": 2, "task_version": trigger.task_version + 1}
    with workspace.scope():
        assert (await task_service.get(shared.id)).version == changed["task_version"]
    async with async_session_maker() as db:
        member = await db.get(TaskParticipant, key)
        assert not member.can_run and member.can_edit_queries
        paused = await db.get(TaskTrigger, trigger.trigger_id)
        assert not paused.enabled and paused.revision == 2 and paused.next_due_at is None
        assert paused.search_from is paused.search_hold is None
        versions = await db.scalars(
            select(TaskPlanRevision).filter_by(task_id=shared.id).order_by(TaskPlanRevision.revision)
        )
        assert [editable_queries(row)[0]["queries"] for row in versions] == [["first"], ["two words", "second"]]
        assert await db.scalar(select(TaskRun.id).filter_by(task_id=shared.id)) is None


@pytest.mark.parametrize("send", [_cli, _agent])
async def test_watch_is_self_only_and_cannot_grant_rights(workspace, shared, send, monkeypatch):
    monkeypatch.setattr(cli, "_SCOPE", {})
    tenant_id, owner = workspace.tenants[0].id, workspace.user.id
    args = dict(task_id=shared.id, role="watcher", user_id=owner, enabled=True, expected_version=shared.version)

    async def watch(**changes):
        return await send(tenant_id, owner, "work_task_set_participant", {**args, **changes}, True)

    assert (await watch(user_id=workspace.other_user.id))["code"] == "work_task_denied"
    assert (await watch(can_run=True))["code"] == "work_task_denied"
    assert (await watch(can_edit_queries=True))["code"] == "work_task_denied"
    watched = await watch()
    assert watched["version"] == shared.version + 1
    key = (tenant_id, shared.id, owner, "watcher")
    async with async_session_maker() as db:
        row = await db.get(TaskParticipant, key)
        assert not row.can_run and not row.can_edit_queries
    removed = await watch(enabled=False, expected_version=watched["version"])
    assert removed["version"] == watched["version"] + 1
    async with async_session_maker() as db:
        assert await db.get(TaskParticipant, key) is None
