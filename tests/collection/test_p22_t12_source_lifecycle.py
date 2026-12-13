"""Task removal keeps sources. Deleting a source is a separate, confirmed operation."""

import asyncio
import json

import pytest
from typer.testing import CliRunner

from app.agent import tools
from app.agent.confirmation import confirmed_dispatch_scope
from app.agent.identity import RuntimeIdentity, memory_actor_scope
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.models import AgentTask, Source
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.source_deletion import SourceDeleteBlocked, delete_source
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.types import SourceType
from cli.commands import sources
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("bulk", [False, True])
async def test_task_removal_preserves_private_lanes_without_activating_them_globally(workspace, vk_sources, bulk):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task = AgentTask(tenant_id=tenant, name="Test lane", job_type="collect", cron_expr="0 9 * * *")
            db.add(task)
            await db.flush()
            shared = await db.get(Source, vk_sources[0])
            owned = Source(
                tenant_id=tenant,
                platform_id=shared.platform_id,
                name="Owned query",
                external_id="lane",
                source_type=SourceType.SEARCH,
                owner_task_id=task.id,
                owner_user_id=workspace.user.id,
                is_active=True,
            )
            db.add(owned)
            await db.flush()
            for source_id in (owned.id, shared.id):
                await db.execute(agent_task_sources.insert().values(agent_task_id=task.id, source_id=source_id))
        if bulk:
            assert await AgentTask.objects.delete(id=task.id) == 1
        else:
            assert await AgentTask.objects.delete_by_id(task.id)
        kept = await Source.objects.get(id=owned.id)
        assert kept is not None and kept.owner_task_id is None and not kept.is_active
        assert kept.owner_user_id == workspace.user.id and kept.external_id == "lane"
        assert (await Source.objects.get(id=shared.id)).is_active


async def test_current_canonical_binding_blocks_source_deletion(workspace, vk_sources):
    with workspace.scope():
        note = await task_service.create(CreateTask(title="Private collection"))
        await execution_plan_service.publish(note.id, note.version, _vk_collect(vk_sources[0]))
        async with async_session_maker() as session, session.begin():
            result = await delete_source(session, source_id=vk_sources[0], tenant_id=workspace.tenants[0].id)
            assert isinstance(result, SourceDeleteBlocked) and result.reason == "source_in_task_plan"
            assert not result.blocking_tasks
        from app.web.sources import _delete_blockers

        row = await Source.objects.get(id=vk_sources[0])
        assert row and row.id in await _delete_blockers([row], {})
        result = await asyncio.to_thread(
            CliRunner().invoke,
            sources.app,
            [
                "--tenant",
                str(workspace.tenants[0].id),
                "--user",
                str(workspace.user.id),
                "delete",
                str(row.id),
                "--confirm",
            ],
        )
        assert result.exit_code == 1 and json.loads(result.stdout)["code"] == "source_in_task_plan"
        assert await Source.objects.get(id=row.id)


async def test_agent_source_delete_requires_exact_confirmation_and_permission(workspace, vk_sources):
    actor = workspace.user
    identity = RuntimeIdentity(
        tenant_id=workspace.tenants[0].id,
        user_id=actor.id,
        membership_id=1,
        channel="web",
        chat_id="chat",
        external_user_id=str(actor.id),
        membership_role_id=1,
        user_role_id=actor.role_id,
        is_owner=True,
        user=actor,
        workspace_role_codename="owner",
        ai_chat_enabled=True,
    )
    spec = tools.get_tool("source_delete")
    assert spec and spec.confirm and spec.required_permission == "collection.source.delete"
    own, foreign = ({"source_id": i} for i in vk_sources)
    with workspace.scope(grants=workspace_grants("viewer")):
        assert json.loads(await tools.execute("source_delete", own))["code"] == "permission_denied"
    with workspace.scope(), memory_actor_scope(actor.id, True):
        assert json.loads(await tools.execute("source_delete", own))["code"] == "confirmation_required"
        with confirmed_dispatch_scope(identity, spec, foreign):
            assert json.loads(await tools.execute("source_delete", foreign))["code"] == "source_not_found"
        with confirmed_dispatch_scope(identity, spec, own):
            assert json.loads(await tools.execute("source_delete", foreign))["code"] == "confirmation_required"
            assert json.loads(await tools.execute("source_delete", own))["status"] == "deleted"
            assert json.loads(await tools.execute("source_delete", own))["code"] == "confirmation_required"
        assert await Source.objects.get(id=vk_sources[0]) is None
    with workspace.scope(1):
        assert await Source.objects.get(id=vk_sources[1])


async def test_cli_source_delete_checks_member_and_confirmation(workspace, vk_sources):
    async def invoke(user, *args):
        return await asyncio.to_thread(
            CliRunner().invoke,
            sources.app,
            ["--tenant", str(workspace.tenants[0].id), "--user", str(user.id), "delete", str(vk_sources[0]), *args],
        )

    assert (await invoke(workspace.user)).exit_code != 0
    assert (await invoke(workspace.other_user, "--confirm")).exit_code == 1
    with workspace.scope():
        assert await Source.objects.get(id=vk_sources[0])
    result = await invoke(workspace.user, "--confirm")
    assert result.exit_code == 0, (result.stdout, result.exception)
    assert json.loads(result.stdout)["status"] == "deleted"
    with workspace.scope():
        assert await Source.objects.get(id=vk_sources[0]) is None
