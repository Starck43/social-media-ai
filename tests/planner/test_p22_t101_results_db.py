"""Result access and retention across isolated schedule storage reversal."""

import pytest
from sqlalchemy import text

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentTask, CollectedItem, Job
from app.models.planner import TaskRun
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.source_deletion import SourceDeleteScopeError, verified_source_contraction
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace import task_hub, task_surface
from app.services.workspace.task_result_deletion import delete_task_results, reclaim_task_artifacts
from app.services.workspace.task_results_view import task_results_payload
from tests.planner.test_p22_t58_result_deletion_db import _raw, _run, _task
from tests.shared.maintenance_storage import contract_schedules, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def owned_result(drill, workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id = vk_sources[0]
    task_id = await _task(workspace, source_id)
    with workspace.scope():
        admitted = await api.run_task(task_id, "synthetic-result")
    raw_id = await _raw(workspace.tenants[0].id, source_id, run_id=admitted.job_id)
    run_id = await _run(workspace, task_id, source_id, raw_id, admitted=admitted)
    return task_id, run_id, raw_id


async def test_result_history_and_visibility_across_reversal(workspace, owned_result):
    task_id, run_id, raw_id = owned_result

    async def history():
        with workspace.scope():
            (receipt,) = await task_hub.run_history(task_id)
            assert (receipt["task_id"], receipt["run_id"], receipt["status"]) == (task_id, run_id, "done")
            actions = await task_surface.canonical_task_actions(task_id)
            assert actions["latest_run"] == {"run_id": run_id, "status": "done"}
        with workspace.scope(1):
            for read in (task_hub.run_history, task_results_payload, task_surface.canonical_task_actions):
                with pytest.raises(PlannerUnavailable):
                    await read(task_id)
        return receipt

    before = await history()
    async with without_schedules(seal=True, sources=True):
        assert await history() == before
        with workspace.scope():
            assert (await task_results_payload(task_id))["collected_items"]
            assert await delete_task_results(task_id, "collected") == {"removed": 1, "deleted": 1, "retained_shared": 0}
    assert await history() == before
    async with async_session_maker() as db:
        row = await db.get(CollectedItem, raw_id)
        assert row.text is None and row.selection_status == "deleted" and row.content_hash == "one"
        run = await db.get(TaskRun, run_id)
        assert run.result["steps"] == {"collect": {"count": 1}}
        assert (await db.get(Job, run.job_id)).status == "done"


async def test_job_seal_alone_cannot_authorize_erasure(workspace, owned_result):
    task_id, run_id, raw_id = owned_result
    async with without_schedules(seal=True):
        with workspace.scope(), pytest.raises(SourceDeleteScopeError):
            await delete_task_results(task_id, "collected")
    async with async_session_maker() as db:
        assert (await db.get(CollectedItem, raw_id)).text
        assert (await db.get(TaskRun, run_id)).result["artifacts"]["step"][0]["id"] == raw_id


@pytest.mark.parametrize("legacy", [True, False])
async def test_another_source_binding_preserves_owned_content(workspace, vk_sources, owned_result, legacy):
    task_id, _, raw_id = owned_result
    if legacy:
        async with async_session_maker() as db, db.begin():
            schedule = AgentTask(
                tenant_id=workspace.tenants[0].id,
                name="Historical reader",
                job_type="collect",
                cron_expr="@once",
                is_active=False,
            )
            db.add(schedule)
            await db.flush()
            await db.execute(agent_task_sources.insert().values(agent_task_id=schedule.id, source_id=vk_sources[0]))
    else:
        await _task(workspace, vk_sources[0])

    async def remove():
        with workspace.scope():
            assert await delete_task_results(task_id, "collected") == {"removed": 1, "deleted": 0, "retained_shared": 1}
            assert not (await task_results_payload(task_id))["collected_items"]

    if legacy:
        await remove()
    else:
        async with without_schedules(seal=True, sources=True):
            await remove()
    async with async_session_maker() as db:
        assert (await db.get(CollectedItem, raw_id)).text == "Stored publication"


async def test_physical_reclaim_requires_proof_and_rolls_back(workspace, owned_result):
    task_id, run_id, raw_id = owned_result
    tenant_id = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            run = await db.get(TaskRun, run_id)
            point = await db.begin_nested()
            await db.execute(
                text("ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT t101_no_links CHECK (false)")
            )
            async with verified_source_contraction(db):
                await contract_schedules(db)
                await reclaim_task_artifacts(db, tenant_id, {task_id}, [run], [run])
                assert await db.get(CollectedItem, raw_id) is None
            await point.rollback()
            assert (await db.get(CollectedItem, raw_id)).text == "Stored publication"
            retry = await db.begin_nested()
            await contract_schedules(db)
            with pytest.raises(SourceDeleteScopeError):
                await reclaim_task_artifacts(db, tenant_id, {task_id}, [run], [run])
            assert (await db.get(CollectedItem, raw_id)).text == "Stored publication"
            await retry.rollback()
