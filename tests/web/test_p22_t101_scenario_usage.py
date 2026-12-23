"""Scenario usage and safe deletion on both sides of the private storage rehearsal."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import joinedload

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.models import AgentScenario, AgentTask, TaskPlanRevision, TenantUser
from app.models.planner import Task, TaskTrigger
from app.services.ai.scenario import _legacy_scenario_storage, scenario_service
from app.services.execution_plan_contracts import Binding, map_social_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_triggers import task_trigger_service
from app.types import ActionType
from app.web.perms import WebPerms
from app.web.scenarios import _scenario_usage_map
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import contract_schedules, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _request(workspace, index=0, *, grants=None):
    tenant = workspace.tenants[index].id
    async with async_session_maker() as db:
        member = await db.scalar(
            select(TenantUser)
            .options(joinedload(TenantUser.role))
            .where(TenantUser.user_id == workspace.user.id, TenantUser.tenant_id == tenant)
        )
    perms = WebPerms(workspace.user, [member], tenant, workspace_grants("owner") if grants is None else grants)
    return SimpleNamespace(state=SimpleNamespace(tenant_id=tenant, web_perms=perms))


@pytest.fixture
async def linked(drill, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Method", base_prompt="Synthetic analysis")
        task = await task_service.create(CreateTask(title="Current"))
        access = {"mode": "api"}
        plan = map_social_plan(
            {
                "task_plan": {
                    "source_scope": "selected",
                    "source_ids": [vk_sources[0]],
                    "scenario_id": scenario.id,
                    "trigger": {"type": "schedule", "cron": "0 9 * * *"},
                    "vk_access": access,
                },
                "collect_before_analyze": True,
            },
            job_type="analyze",
            bindings=(Binding(name="vk", capability="vk.posts.read", resource_id=vk_sources[0], vk_access=access),),
        )
        plan = plan.model_copy(update={"pay_with_own_account": True})
        ref = await execution_plan_service.publish(task.id, task.version, plan.model_dump_json())
        await task_trigger_service.configure(
            task_id=task.id, revision=ref.revision, expected_version=ref.task_version, enabled=True
        )
        return scenario.id, task.id


async def test_usage_retains_visible_task_and_rejects_stale_workspace(workspace, linked):
    sid, tid = linked
    with workspace.scope():
        request = await _request(workspace)
        before = await _scenario_usage_map(request)
        (item,) = before[sid]
        assert item["id"] == tid and item["href"] == f"/web/tasks/{tid}" and item["can_edit"]
        async with without_schedules(seal=True, scenarios=True):
            assert await _scenario_usage_map(request) == before
            assert await _scenario_usage_map(request, only_scenario_id=sid) == before
            assert await _scenario_usage_map(request, only_scenario_id=sid + 1) == {}
        assert await _scenario_usage_map(request) == before
        assert await _scenario_usage_map(await _request(workspace, 1)) == {}
    with workspace.scope(1):
        assert await _scenario_usage_map(await _request(workspace, 1)) == {}


async def test_unsealed_storage_never_looks_empty_or_allows_deletion(workspace, linked):
    sid, tid = linked
    with workspace.scope():
        request = await _request(workspace)
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await _scenario_usage_map(request)
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await scenario_service.delete_scenario_safely(sid, tenant_id=request.state.tenant_id)
        assert (await _scenario_usage_map(request))[sid][0]["id"] == tid
        async with async_session_maker() as db:
            assert (await db.get(Task, tid)).paused_at is None
            assert await db.scalar(select(TaskTrigger.enabled).where(TaskTrigger.task_id == tid))


async def test_delete_preserves_original_revision_and_pauses_after_contraction(workspace, linked):
    sid, tid = linked
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            original = (await db.get(TaskPlanRevision, (tenant, tid, 1))).definition_encrypted
        async with without_schedules(seal=True, scenarios=True):
            result = await scenario_service.delete_scenario_safely(
                sid, tenant_id=tenant, actor_user_id=workspace.user.id
            )
            assert result["deleted"] and result["paused_tasks"] == result["total_paused"] == 1
            assert result["detached_legacy_tasks"] == 0
        assert await _scenario_usage_map(await _request(workspace)) == {}
        async with async_session_maker() as db:
            assert await db.get(AgentScenario, sid) is None
            assert (await db.get(Task, tid)).paused_at is not None
            assert (await db.get(TaskPlanRevision, (tenant, tid, 1))).definition_encrypted == original
            trigger = await db.scalar(select(TaskTrigger).where(TaskTrigger.task_id == tid))
            assert trigger.revision == 2 and not trigger.enabled and trigger.next_due_at is None


async def test_mixed_usage_respects_grants_and_detaches_inactive_rows_too(workspace, linked):
    sid, tid = linked
    tenant = workspace.tenants[0].id
    with workspace.scope():
        rows = [
            await create_legacy_schedule(
                tenant_id=tenant,
                name=name,
                agent_scenario_id=sid,
                job_type="analyze",
                cron_expr="0 8 * * *",
                is_active=active,
            )
            for name, active in (("Archived", False), ("Earlier", True))
        ]
        usage = await _scenario_usage_map(await _request(workspace))
        assert [row["name"] for row in usage[sid]] == ["Current", "Earlier"]
        assert usage[sid][0]["id"] == tid
        legacy = await _request(workspace, grants=frozenset({("agenttask", ActionType.VIEW)}))
        assert (await _scenario_usage_map(legacy, only_scenario_id=sid))[sid] == usage[sid][1:]
        planner = await _request(workspace, grants=frozenset({("plannertask", ActionType.VIEW)}))
        assert (await _scenario_usage_map(planner))[sid] == [dict(usage[sid][0], can_edit=False)]
        assert await _scenario_usage_map(await _request(workspace, grants=frozenset())) == {}
        result = await scenario_service.delete_scenario_safely(sid, tenant_id=tenant, actor_user_id=workspace.user.id)
        assert result["paused_legacy_tasks"] == 1 and result["detached_legacy_tasks"] == 2
        assert result["total_paused"] == 2
        for row in rows:
            stored = await AgentTask.objects.get(id=row.id)
            assert stored.agent_scenario_id is None and not stored.is_active


async def test_job_seal_alone_cannot_authorize_detaching_parked_links(workspace, linked):
    sid, _ = linked
    with workspace.scope():
        request = await _request(workspace)
        async with without_schedules(seal=True):
            with pytest.raises(RuntimeError, match="scenario guard missing"):
                await scenario_service.delete_scenario_safely(sid, tenant_id=request.state.tenant_id)
        assert sid in await _scenario_usage_map(request)


async def test_usage_rejects_a_request_for_another_workspace(workspace, linked):
    with workspace.scope():
        assert await _scenario_usage_map(await _request(workspace, 1)) == {}


async def test_physical_contraction_allows_orm_delete_and_rollback(drill, workspace):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        scenario = await AgentScenario.objects.create(tenant_id=tenant, name="Standalone", base_prompt="Synthetic")
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            assert not await _legacy_scenario_storage(db)
            await db.delete(await db.get(AgentScenario, scenario.id))
            await db.flush()
            assert await db.get(AgentScenario, scenario.id) is None
            await point.rollback()
            assert await _legacy_scenario_storage(db)
            assert await db.get(AgentScenario, scenario.id) is not None


async def test_unrecognized_parking_schema_still_owns_scenario_fk(drill):
    async with without_schedules(seal=True):
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await db.execute(text("ALTER SCHEMA t101_hold RENAME TO t101_unrecognized"))
            with pytest.raises(RuntimeError, match="scenario guard missing"):
                await _legacy_scenario_storage(db)
            await point.rollback()
