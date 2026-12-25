"""Private lane ownership supersedes a previously published shared binding."""

import pytest

from app.core.database import async_session_maker
from app.models import Source
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import _dynamic_sources, execution_plan_service
from app.services.task_plans import parse_task_plan
from app.web.task_editor import _sources
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_private_lane_leaves_editor_explicit_and_dynamic_reads(workspace, vk_sources):
    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    identity = (tenant, workspace.user.id)
    plan = parse_task_plan({"platforms": ["vk"], "source_scope": "all", "vk_access": {"mode": "api"}})
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Scope check"))
        saved = await execution_plan_service.publish(card.id, card.version, _vk_collect(own))
        async with async_session_maker() as db, db.begin():
            resources = await _dynamic_sources(db, identity, plan)
            assert [r.selection.resource_id for r in resources] == [own]
            assert await _sources(db, identity, [own])
            assert not await _sources(db, identity, [foreign])
            owner = AgentTask(
                tenant_id=tenant, name="Private", cron_expr="0 9 * * *", job_type="collect", is_active=False
            )
            db.add(owner)
            await db.flush()
            (await db.get(Source, own)).owner_task_id = owner.id
        async with async_session_maker() as db:
            assert not await _sources(db, identity, [own])
            with pytest.raises(ExecutionPlanError, match="no_authorized_sources"):
                await _dynamic_sources(db, identity, plan)
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.load_for_admission(card.id, saved.revision)
