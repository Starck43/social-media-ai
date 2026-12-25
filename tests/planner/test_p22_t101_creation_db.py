"""Preserve scoped historical links without exposing legacy creation services."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import Job
from app.services import task_creation, task_preparation
from app.services.planner.legacy_migration import project_legacy_task
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.workspace import task_surface
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.shared import legacy_assignment
from tests.shared.legacy_schedules import AgentTask, schedule_rows

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy


def test_legacy_persistence_is_absent_and_plan_exports_keep_identity():
    writers = {"create_linked_assignment", "persist_task_create", "create_task_with_sources"}
    for module in (task_creation, task_surface):
        assert writers.isdisjoint(vars(module)), (module.__name__, writers.intersection(vars(module)))
    retired = {
        "_result",
        "result_preview",
        "apply_result",
        "linked_planner",
        "quick_create",
        "REFERENCE_KEY",
        "AgentTask",
    }
    assert retired.isdisjoint(vars(task_surface))
    for name in (
        "TaskPlanCreate",
        "TaskPlanCreateConflict",
        "prepare_task_plan_create",
        "project_task_plan_create",
        "resolve_task_plan_create",
    ):
        assert getattr(task_creation, name) is getattr(task_preparation, name)


@pytest.mark.asyncio
async def test_historical_assignment_shares_card_and_keeps_result_scoped(workspace):
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        planner = await legacy_assignment.quick_create("Historical assignment")
        values = dict(name="Old collection", cron_expr="@once", job_type="collect", is_active=False)
        args = dict(tenant_id=tenant_id, planner_id=planner.id, task_values=values, source_ids=[])
        with pytest.raises(PlannerConflict, match="planner_changed"):
            await legacy_assignment.create_linked_assignment(**args, expected_version=planner.version + 1)
        agent = await legacy_assignment.create_linked_assignment(**args, expected_version=planner.version)
        assert agent.payload["planner_reference"] == {"tenant_id": tenant_id, "task_id": planner.id}
        assert (await legacy_assignment.linked_planner(agent))["task"].id == planner.id
        card = await project_legacy_task(tenant_id, "planner", planner.id)
        assert (await project_legacy_task(tenant_id, "agent", agent.id)).id == card.id
        async with async_session_maker() as db, db.begin():
            assert (await db.scalars(select(AgentTask.id).filter_by(tenant_id=tenant_id))).all() == [agent.id]
            job = Job(
                tenant_id=tenant_id,
                agent_task_id=agent.id,
                job_type="collect",
                status="done",
                run_at=datetime.now(timezone.utc),
                result={"collected": 2},
            )
            db.add(job)
            await db.flush()
        preview = await legacy_assignment.result_preview(agent.id, job.id)
        assert preview["task"].id == planner.id
    with workspace.scope(index=1):
        with pytest.raises(PlannerUnavailable):
            await project_legacy_task(workspace.tenants[1].id, "agent", agent.id)
        assert await legacy_assignment.linked_planner(agent) == {"status": "unavailable"}
        with pytest.raises(PlannerUnavailable, match="result_unavailable"):
            await legacy_assignment.result_preview(agent.id, job.id)


@pytest.mark.parametrize("entry", ["bound", "manager", "operator", "bypass"])
async def test_retired_schedule_create_does_not_insert_even_with_grants(workspace, entry):
    from app.core.permissions import operator_permission_scope
    from app.core.tenant_context import tenant_scope
    from app.tasks.schedule_storage import ScheduleRetired

    tenant = workspace.tenants[0].id
    values = dict(name="Stale writer", cron_expr="@once", job_type="collect", tenant_id=tenant)
    if entry == "operator":
        with tenant_scope(tenant), operator_permission_scope():
            with pytest.raises(ScheduleRetired, match="retired_schedule_create"):
                await ScheduleCommands().reject_create(**values)
    elif entry == "bypass":
        with tenant_scope(bypass=True), pytest.raises(ScheduleRetired, match="retired_schedule_create"):
            await ScheduleCommands().reject_create(**values)
    elif entry == "bound":
        with workspace.scope(), pytest.raises(ScheduleRetired, match="retired_schedule_create"):
            await ScheduleCommands().reject_create(**values)
    else:
        with workspace.scope():
            async with async_session_maker() as db, db.begin():
                with pytest.raises(ScheduleRetired, match="retired_schedule_create"):
                    await ScheduleCommands().reject_create(**values, session=db)
                assert await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant)) is None
    with workspace.scope():
        assert not await schedule_rows.filter(tenant_id=tenant).exists()
        assert not await Job.objects.filter(tenant_id=tenant).exists()


async def test_historical_insert_keeps_grants_scope_validation_and_caller_rollback(workspace):
    from app.core.access_catalog import workspace_grants
    from app.core.permissions import PermissionDeniedError
    from app.core.tenant_context import TenantContextError
    from app.models import AgentScenario
    from tests.shared.legacy_task_creation import create_legacy_schedule

    values = dict(name="Historical assignment", cron_expr="@once", job_type="collect")
    with workspace.scope(grants=workspace_grants("viewer")):
        for create in (ScheduleCommands().reject_create, create_legacy_schedule):
            with pytest.raises(PermissionDeniedError, match="agenttask.create"):
                await create(session=object(), **values)
    with workspace.scope(1):
        foreign = await AgentScenario.objects.create(name="Other workspace", base_prompt="Synthetic")
    with workspace.scope():
        with pytest.raises(TenantContextError, match="Refusing to create"):
            await create_legacy_schedule(**values, tenant_id=workspace.tenants[1].id)
        with pytest.raises(ValueError, match="Scenario is unavailable"):
            await create_legacy_schedule(**values, agent_scenario_id=foreign.id)
        for create in (ScheduleCommands().reject_create, create_legacy_schedule):
            with pytest.raises(ValueError, match="server-managed"):
                await create(**values, launch_key="forged")
            with pytest.raises(ValueError, match="relationships"):
                await create(**values, sources=[])
        async with async_session_maker() as db:
            task = await create_legacy_schedule(**values, session=db)
            assert task.tenant_id == workspace.tenants[0].id
            assert await db.scalar(select(AgentTask.id).filter_by(name=values["name"])) == task.id
            await db.rollback()
        assert not await schedule_rows.filter(name=values["name"]).exists()
