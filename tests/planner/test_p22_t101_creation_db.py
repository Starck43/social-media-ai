"""Preserve scoped historical links without exposing legacy creation services."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import AgentTask, Job
from app.services import task_creation, task_preparation
from app.services.planner.legacy_migration import project_legacy_task
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.workspace import task_surface
from app.services.workspace.task_surface import create_linked_assignment

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = pytest.mark.tenancy


def test_legacy_persistence_is_absent_and_plan_exports_keep_identity():
    writers = {"create_linked_assignment", "persist_task_create", "create_task_with_sources"}
    for module in (task_creation, task_surface):
        assert writers.isdisjoint(vars(module)), (module.__name__, writers.intersection(vars(module)))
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
        planner = await task_surface.quick_create("Historical assignment")
        values = dict(name="Old collection", cron_expr="@once", job_type="collect", is_active=False)
        args = dict(tenant_id=tenant_id, planner_id=planner.id, task_values=values, source_ids=[])
        with pytest.raises(PlannerConflict, match="planner_changed"):
            await create_linked_assignment(**args, expected_version=planner.version + 1)
        agent = await create_linked_assignment(**args, expected_version=planner.version)
        assert agent.payload["planner_reference"] == {"tenant_id": tenant_id, "task_id": planner.id}
        assert (await task_surface.linked_planner(agent))["task"].id == planner.id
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
        preview = await task_surface.result_preview(agent.id, job.id)
        assert preview["task"].id == planner.id
    with workspace.scope(index=1):
        assert await task_surface.linked_planner(agent) == {"status": "unavailable"}
        with pytest.raises(PlannerUnavailable, match="result_unavailable"):
            await task_surface.result_preview(agent.id, job.id)
