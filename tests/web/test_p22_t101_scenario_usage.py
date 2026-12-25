"""Scenario usage and safe deletion on both sides of the private storage rehearsal."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import AgentScenario, TaskPlanRevision, TenantUser
from app.models.planner import Task, TaskTrigger
from app.services.ai.scenario import (
    _scenario_schedule_model,
    active_scenario_schedules,
    linked_source_scenario,
    scenario_service,
)
from app.services.execution_plan_contracts import Binding, map_social_plan
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_triggers import task_trigger_service
from app.types import ActionType
from app.web.perms import WebPerms
from app.web.scenarios import _scenario_usage_map
from tests.shared.legacy_schedules import AgentTask, schedule_rows
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import (
    contract_schedules,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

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
            stored = await schedule_rows.get(id=row.id)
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
            assert await _scenario_schedule_model(db) is None
            await db.delete(await db.get(AgentScenario, scenario.id))
            await db.flush()
            assert await db.get(AgentScenario, scenario.id) is None
            await point.rollback()
            assert await _scenario_schedule_model(db) is AgentTask
            assert await db.get(AgentScenario, scenario.id) is not None


async def test_unrecognized_parking_schema_still_owns_scenario_fk(drill):
    async with without_schedules(seal=True):
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await db.execute(text("ALTER SCHEMA t101_hold RENAME TO t101_unrecognized"))
            with pytest.raises(RuntimeError, match="scenario guard missing"):
                await _scenario_schedule_model(db)
            await point.rollback()


@pytest.mark.parametrize("consumer", ["source", "usage", "delete"])
async def test_contracted_scenario_paths_skip_model_resolution(workspace, linked, vk_sources, consumer):
    sid, _ = linked
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True, sources=True, scenarios=True):
            with observed_schedule_imports() as imports, observed_sql() as queries:
                if consumer == "source":
                    assert await linked_source_scenario(vk_sources[0], tenant) is None
                elif consumer == "usage":
                    assert await active_scenario_schedules(tenant, sid) == []
                else:
                    assert await scenario_service.delete_scenario(sid)
            assert imports == []
            assert not any("FROM t12_drill.agent_tasks" in query for query in queries)


@pytest.mark.parametrize("bad", [True, False, 0, -1, "1", 1.0, 2**31])
async def test_invalid_scenario_references_stop_before_sql(workspace, drill, bad):
    tenant = workspace.tenants[0].id
    with workspace.scope(), observed_sql() as queries:
        assert await linked_source_scenario(bad, tenant) is None
        assert await linked_source_scenario(1, bad) is None
        assert await active_scenario_schedules(tenant, bad) == []
        assert await active_scenario_schedules(bad, None) == []
        for sid, scope, actor in ((bad, tenant, None), (1, bad, None), (1, tenant, bad)):
            result = await scenario_service.delete_scenario_safely(sid, tenant_id=scope, actor_user_id=actor)
            assert result["not_found"] and not result["deleted"] and result["total_paused"] == 0
        assert queries == []


@pytest.mark.parametrize("scope", ["foreign", "bypass", "unselected", "operator"])
async def test_scenario_links_require_selected_workspace(workspace, linked, vk_sources, scope):
    sid, tid = linked
    tenant, other = (row.id for row in workspace.tenants)
    selected = other if scope in ("foreign", "operator") else None
    with tenant_scope(selected, bypass=scope in ("bypass", "operator")), observed_sql() as queries:
        assert await linked_source_scenario(vk_sources[0], tenant) is None
        assert await active_scenario_schedules(tenant, sid) == []
        result = await scenario_service.delete_scenario_safely(sid, tenant_id=tenant)
        assert result["not_found"] and not result["deleted"]
        assert queries == []
    async with async_session_maker() as db:
        assert await db.get(AgentScenario, sid) is not None
        assert (await db.get(Task, tid)).paused_at is None


async def test_scenario_delete_api_form_uses_selected_workspace(workspace, linked):
    sid, tid = linked
    with workspace.scope(1):
        assert not await scenario_service.delete_scenario(sid)
    async with async_session_maker() as db:
        assert await db.get(AgentScenario, sid) is not None
        assert (await db.get(Task, tid)).paused_at is None
        assert await db.get(TaskPlanRevision, (workspace.tenants[0].id, tid, 2)) is None
    with workspace.scope():
        assert await scenario_service.delete_scenario(sid)


async def test_scenario_delete_refuses_foreign_schedule_detach(workspace, linked):
    sid, tid = linked
    # Normal writes must fail. Simulate pre-existing drift only in the private drill.
    with workspace.scope(1):
        row = await create_legacy_schedule(name="Other", job_type="analyze", cron_expr="0 7 * * *", is_active=True)
    async with async_session_maker() as db, db.begin():
        with pytest.raises(IntegrityError, match="Invalid workspace scenario binding"):
            async with db.begin_nested():
                (await db.get(AgentTask, row.id)).agent_scenario_id = sid
                await db.flush()
        await db.execute(text("ALTER TABLE t12_drill.agent_tasks DISABLE TRIGGER guard_task_scenario_binding"))
        (await db.get(AgentTask, row.id)).agent_scenario_id = sid
        await db.flush()
        await db.execute(text("ALTER TABLE t12_drill.agent_tasks ENABLE TRIGGER guard_task_scenario_binding"))
    with workspace.scope():
        assert not await scenario_service.delete_scenario(sid)
    async with async_session_maker() as db:
        foreign = await db.get(AgentTask, row.id)
        assert foreign.agent_scenario_id == sid and foreign.is_active
        assert await db.get(AgentScenario, sid) is not None
        assert (await db.get(Task, tid)).paused_at is None
        assert await db.scalar(select(TaskTrigger.enabled).where(TaskTrigger.task_id == tid))


async def test_historical_usage_reads_only_display_fields(workspace, linked):
    sid, _ = linked
    tenant = workspace.tenants[0].id
    with workspace.scope():
        rows = [
            await create_legacy_schedule(
                name=name, agent_scenario_id=sid, job_type="analyze", cron_expr="0 7 * * *", is_active=True
            )
            for name in ("Zulu", "Alpha", "current")
        ]
        with observed_sql() as queries:
            visible = await active_scenario_schedules(tenant, sid)
        assert [(r.id, r.name, r.agent_scenario_id) for r in visible] == [
            (r.id, r.name, sid) for r in (rows[1], rows[0], rows[2])
        ]
        (read,) = [q for q in queries if "FROM t12_drill.agent_tasks" in q]
        assert not any(column in read for column in ("payload", "cron_expr", "last_error"))
        usage = await _scenario_usage_map(await _request(workspace))
        assert [item["name"] for item in usage[sid]] == ["Alpha", "Current", "Zulu"]
    with tenant_scope(tenant, bypass=True):
        assert [r.id for r in await active_scenario_schedules(tenant, None)] == [r.id for r in visible]


async def test_agent_delete_never_coerces_a_scenario_id(workspace, linked):
    from app.agent.toolset.scenarios import scenario_delete

    sid, tid = linked
    with workspace.scope():
        with observed_sql() as queries:
            for bad in (float(sid), str(sid), True, 2**31):
                assert "не найден" in (await scenario_delete(bad))["error"]
            assert queries == []
        result = await scenario_delete(sid)
        assert result == {
            "status": "deleted",
            "id": sid,
            "name": "Method",
            "tasks_paused": 1,
            "tasks_left_without_scenario": 1,
        }
    async with async_session_maker() as db:
        assert (await db.get(Task, tid)).paused_by_user_id == workspace.user.id


async def test_web_delete_checks_workspace_and_argument_before_lookup(workspace, linked):
    from app.admin.csrf import CSRFTokenManager
    from app.web.scenarios import scenario_delete

    sid, _ = linked
    with workspace.scope():
        request = await _request(workspace)
        manager = CSRFTokenManager("synthetic scenario deletion")
        request.app = SimpleNamespace(state=SimpleNamespace(csrf_manager=manager))
        request.state.web_user = workspace.user
        request.session = {}
        token = manager.generate_token()
        with observed_sql() as queries:
            response = await scenario_delete(request, sid, "invalid")
            assert response.headers["location"] == f"/scenarios/{sid}"
            assert "Сессия истекла" in request.session["_flashes"][-1]["text"]
            for tenant, value in ((workspace.tenants[0].id, 2**31), (None, sid), (workspace.tenants[1].id, sid)):
                request.state.tenant_id = tenant
                response = await scenario_delete(request, value, token)
                assert response.status_code == 302 and response.headers["location"] == "/scenarios"
                assert request.session["_flashes"][-1] == {"kind": "error", "text": "Сценарий не найден"}
            assert queries == []
        assert await AgentScenario.objects.get(id=sid) is not None


async def test_pinned_source_refreshes_the_callers_cached_scenario(workspace, linked, vk_sources):
    from sqlalchemy import update

    from tests.shared.legacy_source_links import seed_source_links

    sid, _ = linked
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await create_legacy_schedule(
            name="Paused reader", job_type="analyze", cron_expr="@once", agent_scenario_id=sid, is_active=False
        )
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, task.id, [vk_sources[0]])
        async with async_session_maker() as db:
            cached = await linked_source_scenario(vk_sources[0], tenant, session=db)
            assert cached.base_prompt == "Synthetic analysis"
            async with async_session_maker() as writer, writer.begin():
                await writer.execute(update(AgentScenario).where(AgentScenario.id == sid).values(base_prompt="Current"))
            current = await linked_source_scenario(vk_sources[0], tenant, session=db)
            assert current.id == sid and current.base_prompt == "Current"


async def test_renamed_parked_fk_cannot_authorize_scenario_detachment(drill):
    async with without_schedules(seal=True):
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await db.execute(
                text("ALTER TABLE t101_hold.agent_tasks RENAME CONSTRAINT fk_agent_tasks_agent_scenario TO renamed_pin")
            )
            await db.execute(text("ALTER SCHEMA t101_hold RENAME TO t101_unrecognized"))
            with pytest.raises(RuntimeError, match="scenario guard missing"):
                await _scenario_schedule_model(db)
            await point.rollback()


@pytest.mark.parametrize("replacement", ["missing", "decoy", "wrong_column"])
async def test_parked_scenario_seal_requires_the_original_schedule_table(drill, workspace, vk_sources, replacement):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with without_schedules(seal=True):
            async with async_session_maker() as db:
                point = await db.begin_nested()
                if replacement == "wrong_column":
                    await db.execute(text("""
                        ALTER TABLE t101_hold.agent_tasks
                        ADD CONSTRAINT t101_no_scenario CHECK (launch_job_id IS NULL)
                    """))
                else:
                    await db.execute(text("ALTER TABLE t101_hold.agent_tasks RENAME TO hidden_schedules"))
                    if replacement == "decoy":
                        await db.execute(text("""
                            CREATE TABLE t101_hold.agent_tasks (
                                agent_scenario_id integer REFERENCES t12_drill.agent_scenarios(id) ON DELETE SET NULL,
                                CONSTRAINT t101_no_scenario CHECK (agent_scenario_id IS NULL)
                            )
                        """))
                with pytest.raises(RuntimeError, match="scenario guard missing"):
                    await linked_source_scenario(vk_sources[0], tenant, session=db)
                assert db.get_nested_transaction() is point and await db.scalar(select(1)) == 1
                await point.rollback()


async def test_action_and_scenario_history_after_committed_removal_and_restore(drill, workspace, linked, vk_sources):
    import os

    from app.models import BotAction
    from app.tasks.schedule_storage import ScheduleRetired
    from tests.shared.legacy_source_links import seed_source_links
    from tests.shared.maintenance_storage import committed_contraction

    if not os.getenv("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires a named disposable clone")
    sid, tid = linked
    tenant = workspace.tenants[0].id
    source = vk_sources[0]
    with workspace.scope():
        async with committed_contraction():
            with observed_schedule_imports(managers=True) as imports, observed_sql() as queries:
                async with async_session_maker() as db, db.begin():
                    with pytest.raises(ScheduleRetired):
                        await BotAction.objects.action_limits(71, session=db)
                    with pytest.raises(ScheduleRetired):
                        await BotAction.objects.create(session=db, agent_task_id=71)
                    assert await linked_source_scenario(source, tenant, session=db) is None
                    assert (await BotAction.objects.create(session=db, source_id=source)).agent_task_id is None
                assert await active_scenario_schedules(tenant, sid) == []
                result = await scenario_service.delete_scenario_safely(sid, tenant_id=tenant)
                assert result["deleted"] and result["paused_tasks"] == 1 and result["detached_legacy_tasks"] == 0
                assert imports == []
                assert not any("FROM t12_drill.agent_tasks" in q for q in queries)
        restored = await AgentScenario.objects.create(name="Restored", base_prompt="Synthetic")
        task = await create_legacy_schedule(
            name="Restored", job_type="analyze", cron_expr="@once", agent_scenario_id=restored.id, is_active=False
        )
        async with async_session_maker() as db, db.begin():
            assert (await db.get(Task, tid)).paused_at is not None
            assert await db.get(AgentScenario, sid) is None
            await seed_source_links(db, task.id, [source])
            assert (await linked_source_scenario(source, tenant, session=db)).id == restored.id
            assert (await BotAction.objects.action_limits(task.id, session=db)).id == task.id
            imported = await BotAction.objects.create(session=db, agent_task_id=task.id, source_id=source)
            assert imported.agent_task_id == task.id and imported.tenant_id == tenant
            await db.rollback()
