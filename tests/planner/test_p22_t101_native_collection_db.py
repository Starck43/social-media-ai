"""Exercise the public collection commands with both schedule stores physically absent."""

import asyncio
import os
import re
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.agent.toolset import work_tasks
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import OutcomeAck
from app.jobs.dispatcher import execute_job
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskPlanBinding, TaskRun, TaskTrigger
from app.services.monitoring.collector import ContentCollector
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import handle_task_run
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _schedule(source_id):
    card = await work_tasks.work_task_create({"title": "Native scheduled collection"})
    task_id = card["id"]
    draft = {
        "social_plan": {
            "platforms": ["vk"],
            "source_scope": "selected",
            "source_ids": [source_id],
            "vk_access": {"mode": "api"},
            "window": {"type": "rolling", "days": 7},
            "collection": {"content_types": ["posts"], "limit": 25},
            "trigger": {"type": "schedule", "cron": "0 9 * * *", "timezone": "Europe/Kirov"},
        }
    }
    preview = await work_tasks.work_task_preview(task_id, draft)
    assert preview["runnable"] and not preview["payer_required"]
    saved = await work_tasks.work_task_publish(task_id, preview["task_version"], preview["execution_plan"])
    armed = await work_tasks.work_task_schedule(task_id, True, saved["revision"], saved["task_version"])
    assert armed["enabled"]
    async with async_session_maker() as db:
        binding = (await db.scalars(select(TaskPlanBinding).filter_by(task_id=task_id))).one()
        trigger = (await db.scalars(select(TaskTrigger).filter_by(task_id=task_id))).one()
        assert binding.source_id == source_id and binding.revision == saved["revision"]
        assert not await db.scalar(select(TaskRun.id).filter_by(task_id=task_id))
    return trigger


async def _execute(trigger):
    tenant, due = trigger.tenant_id, trigger.next_due_at
    with tenant_scope(tenant):
        ticks = await asyncio.gather(*(task_trigger_service.tick(tenant, due) for _ in range(2)))
    assert sum(t["enqueued"] for t in ticks) == 1 and not any(t["failed"] for t in ticks)
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).filter_by(task_id=trigger.task_id))).one()
        assert run.trigger_id == trigger.id and run.occurrence_at == due
        assert run.principal_id == trigger.principal_id and run.payer_user_id is None
    claims = await asyncio.gather(*(JobManager.claim_job(run.job_id, now=due) for _ in range(2)))
    (claim,) = [item for item in claims if item is not None]
    outcome = await execute_job(claim, handle_task_run)
    assert outcome.acknowledgement == OutcomeAck.DONE and not outcome.notification_projection_failed
    with tenant_scope(tenant):
        assert (await task_trigger_service.tick(tenant, due))["enqueued"] == 0
    return run


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
async def test_selected_collection_without_schedule_storage(workspace, vk_sources, monkeypatch):
    collect = AsyncMock(return_value={"staged": 0, "content_hashes": []})
    monkeypatch.setattr(ContentCollector, "collect_from_source", collect)
    try:
        async with committed_contraction():
            with observed_schedule_imports(managers=True) as imports, observed_sql() as sql:
                with workspace.scope():
                    trigger = await _schedule(vk_sources[0])
                run = await _execute(trigger)
                collect.assert_awaited_once()
                assert collect.await_args.args[0].id == vk_sources[0]
                assert collect.await_args.kwargs["run_id"] == run.job_id
                with workspace.scope():
                    result = await work_tasks.work_task_results(run.id)
                    history = await work_tasks.work_task_runs(trigger.task_id)
                assert result["run_id"] == run.id
                assert result["items"] == []
                assert result["sources"] == [
                    {"source_id": vk_sources[0], "staged_items": 0},
                    {"source_id": vk_sources[0], "status": "done", "count": 0},
                ]
                (receipt,) = history["items"]
                assert receipt["run_id"] == run.id and receipt["status"] == "done"
            assert not imports
            assert sql and not any(
                re.search(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+["\w.]*agent_task(?:s|_sources)\b', s, re.I) for s in sql
            )
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)
