"""Historical references supply worker values without an editable schedule or a new admission."""

from types import SimpleNamespace

import pytest
from sqlalchemy import inspect

from app.core.database import async_session_maker
from app.jobs import handlers
from app.models import AgentScenario
from app.models.managers.job_manager import JobManager
from app.services.collection.lane_import import plan_lane_import
from app.services.digest.delivery_outcomes import DeliveryFailure
from app.services.digest.job_delivery import _request
from app.services.task_pipeline import _task_view
from app.tasks.schedule_storage import ScheduleRetired
from app.types import AgentActionType, BotTriggerType
from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import (
    contract_schedules,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _seed(db, source, tenant):
    scenario = AgentScenario(tenant_id=tenant, name="Current", base_prompt="Local")
    db.add(scenario)
    await db.flush()
    row = await create_legacy_schedule(
        name="Worker",
        cron_expr="@once",
        job_type="analyze",
        agent_scenario_id=scenario.id,
        payload={"period": "week", "group_by": "sources"},
        dry_run=True,
        trigger_type=BotTriggerType.KEYWORD_MATCH,
        trigger_config={"keywords": ["match"]},
        action_type=AgentActionType.COMMENT,
        rate_limit_per_hour=0,
        cooldown_seconds=19,
        session=db,
    )
    row.launch_job_id = 87
    await seed_source_links(db, row.id, [source])
    await db.flush()
    return row.id, scenario.id


async def test_worker_uses_only_execution_columns_and_detached_relations(drill, workspace, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task_id, scenario_id = await _seed(db, source, tenant)
        with observed_schedule_imports() as imports, observed_sql() as sql:
            task = await handlers._load_task(task_id)
        assert not imports
        assert inspect(task, raiseerr=False) is None
        reads = [q for q in sql if "FROM t12_drill.agent_tasks" in q]
        assert len(reads) == 1
        for column in ("launch_key", "launch_fingerprint", "next_run_at", "last_run_at", "last_status", "last_error"):
            assert f"agent_tasks.{column}" not in reads[0]
            assert not hasattr(task, column)
        assert (task.id, task.tenant_id, task.job_type, task.is_active) == (task_id, tenant, "analyze", True)
        assert (task.cron_expr, task.launch_job_id, task.dry_run) == ("@once", 87, True)
        assert task.agent_scenario_id == task.agent_scenario.id == scenario_id
        assert task.agent_scenario.base_prompt == "Local"
        assert task.trigger_type is BotTriggerType.KEYWORD_MATCH
        assert task.trigger_config == {"keywords": ["match"]}
        assert handlers._resolve_action_type(task) is AgentActionType.COMMENT
        assert (task.rate_limit_per_hour, task.cooldown_seconds) == (0, 19)
        assert handlers._population_platform(task) == "vk"
        assert plan_lane_import(task, [], platform="vk").task_name == "Worker"
        assert [(s.id, s.tenant_id) for s in task.sources if s.platform] == [(source, tenant)]
        assert [s.id for s in await handlers._resolve_sources(task, {"source_ids": [vk_sources[1]]})] == [source]


async def test_lookup_only_consumers_do_not_load_the_historical_mapper(drill, workspace, vk_sources):
    from sqlalchemy import select

    tenant = workspace.tenants[0].id
    jobs = JobManager()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task_id, _ = await _seed(db, vk_sources[0], tenant)
        with observed_schedule_imports() as imports:
            state = await jobs.pipeline_schedule_state(task_id)
            assert (state.id, state.is_active, state.launch_job_id) == (task_id, True, 87)
            async with async_session_maker() as db:
                assert await jobs.schedule_reference_exists(db, tenant, task_id, job_type="analyze", lock=True)
                assert not await jobs.schedule_reference_exists(db, tenant, task_id, job_type="collect")
                assert not await jobs.maintenance_aliases(db, tenant)
                assert not list(await jobs.retention_overrides(db, tenant))
                assert await db.scalar(select(await jobs.launch_reference(db, tenant, 87)))
                assert not await db.scalar(select(await jobs.launch_reference(db, tenant, 86)))
                assert list(await jobs.unmapped_schedule_ids(db, tenant, {task_id})) == [task_id]
                with workspace.scope(1), pytest.raises(PermissionError):
                    await jobs.launch_reference(db, tenant, 87)
        assert not imports


@pytest.mark.parametrize("reader", ["worker", "reference", "launch"])
async def test_projection_preserves_caller_autoflush_and_rollback(drill, workspace, reader):
    from sqlalchemy import select

    tenant = workspace.tenants[0].id
    jobs = JobManager()
    with workspace.scope():
        async with async_session_maker() as db:
            row = await create_legacy_schedule(
                session=db, name="Pending", cron_expr="0 9 * * *", job_type="learn", is_active=True
            )
            await db.flush()
            task_id = row.id

            async def visible():
                if reader == "worker":
                    return (await jobs.schedule_for_job(task_id, session=db)).is_active
                if reader == "reference":
                    return await jobs.schedule_reference_exists(db, tenant, task_id, active_only=True)
                return not await db.scalar(select(await jobs.launch_reference(db, tenant, 87)))

            point = await db.begin_nested()
            row.is_active = False
            row.launch_job_id = 87
            with db.no_autoflush:
                assert await visible()
            assert not await visible()
            await point.rollback()
            assert await visible()
            await db.rollback()


async def test_worker_result_does_not_write_through_the_callers_session(drill, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            task_id, scenario_id = await _seed(db, vk_sources[0], tenant)
            task = await JobManager().schedule_for_job(task_id, session=db)
            task.payload = {"period": "month"}
            task.dry_run = False
            await db.flush()
            current = await JobManager().schedule_for_job(task_id, session=db)
            assert current.payload["period"] == "week" and current.dry_run
            assert current.agent_scenario.id == scenario_id
            await db.rollback()
        assert await handlers._load_task(task_id) is None


async def test_lane_refresh_keeps_admitted_plan_and_only_adds_this_runs_sources(drill, workspace, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task_id, _ = await _seed(db, source, tenant)
        inputs = await handlers._load_task(task_id)
        plan = {"source_scope": "selected", "platforms": ["vk"], "source_ids": [source]}
        payload = {"task_plan": plan, "source_ids": [source]}
        admitted = _task_view(inputs, payload, {"dry_run": False, "trigger_config": {"keywords": ["pinned"]}})
        async with async_session_maker() as db, db.begin():
            generated = await _lane(db, workspace, source, owner_task_id=task_id)
            unrelated = await _lane(db, workspace, source, external_id="later", owner_task_id=task_id)
            await seed_source_links(db, task_id, [generated, unrelated])
        await handlers._refresh_task_sources(admitted)
        assert {s.id for s in admitted.sources} == {source, generated, unrelated}
        assert admitted.payload == payload and not admitted.dry_run and admitted.agent_scenario is None
        assert admitted.trigger_config == {"keywords": ["pinned"]}
        rows = await handlers._resolve_sources(admitted, payload, discovered_source_ids=[generated])
        assert {s.id for s in rows} == {source, generated}
        assert {s.id for s in await handlers._resolve_sources(admitted, payload)} == {source}


async def test_digest_request_keeps_source_and_scenario_without_delivery(drill, workspace, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            task_id, scenario = await _seed(db, source, tenant)
        request = await _request(SimpleNamespace(agent_task_id=task_id), {"period": "day"})
        assert request == {
            "period": "week",
            "source_ids": [source],
            "scenario_id": scenario,
            "group_by": "sources",
            "time_breakdown": False,
        }
        with pytest.raises(DeliveryFailure, match="schedule_unavailable"):
            await _request(SimpleNamespace(agent_task_id=2**31 - 1), {})


async def test_worker_inputs_require_storage_through_removal_and_handback(drill, workspace, vk_sources):
    with workspace.scope():
        async with without_schedules(seal=True, sources=True):
            with observed_schedule_imports() as imports, pytest.raises(ScheduleRetired):
                await handlers._load_task(71)
            assert not imports
            assert await handlers._load_task(None) is None
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            with observed_schedule_imports() as imports, pytest.raises(ScheduleRetired):
                await JobManager().schedule_for_job(71, session=db)
            assert not imports
            await point.rollback()
            own, _ = await _seed(db, vk_sources[0], workspace.tenants[0].id)
            restored = await JobManager().schedule_for_job(own, session=db)
            assert [s.id for s in restored.sources] == [vk_sources[0]]
            assert inspect(restored, raiseerr=False) is None
            await db.rollback()
