"""A historical identifier cannot replace the worker's admitted plan."""

from types import SimpleNamespace

import pytest

from app.core.database import async_session_maker
from app.jobs import handlers
from app.services.digest.job_delivery import _request
from app.services.task_pipeline import _authorized_task
from app.tasks.schedule_storage import ScheduleRetired
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import contract_schedules, observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("consumer", ["worker", "pipeline", "digest", "refresh"])
async def test_no_mutable_worker_inputs_even_before_or_after_reversal(drill, workspace, consumer):
    async def refused(task_id):
        with observed_schedule_imports() as imports, observed_sql() as sql:
            with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                if consumer == "worker":
                    await handlers._load_task(task_id)
                elif consumer == "pipeline":
                    await _authorized_task(
                        SimpleNamespace(id=task_id, tenant_id=workspace.tenants[0].id), {}, stage="collect"
                    )
                elif consumer == "digest":
                    await _request(SimpleNamespace(agent_task_id=task_id), {"period": "day"})
                else:
                    await handlers._refresh_task_sources(SimpleNamespace(id=task_id))
        assert not imports and not sql

    with workspace.scope():
        assert await handlers._load_task(None) is None
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await contract_schedules(db)
            await refused(71)
            await point.rollback()
            own = await create_legacy_schedule(name="Worker", cron_expr="@once", job_type="collect", session=db)
            await refused(own.id)
            await db.rollback()


async def test_selected_worker_inputs_never_broaden_to_other_workspace_sources(drill, workspace, vk_sources):
    local, foreign = vk_sources
    with workspace.scope(), observed_schedule_imports() as imports, observed_sql() as sql:
        plan = {"source_scope": "selected", "source_ids": [local], "platforms": ["vk"]}
        payload = {"task_plan": plan, "source_ids": [local]}
        assert [s.id for s in await handlers._resolve_sources(None, payload)] == [local]
        payload["source_ids"] = [foreign]
        assert await handlers._resolve_sources(None, payload) == []
        payload["source_ids"] = []
        assert await handlers._resolve_sources(None, payload) == []
    assert not imports and not any("agent_tasks" in q or "agent_task_sources" in q for q in sql)
