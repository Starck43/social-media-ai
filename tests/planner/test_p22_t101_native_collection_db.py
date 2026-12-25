"""Exercise the public collection commands with both schedule stores physically absent."""

import asyncio
import os
import re
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.agent.toolset import work_tasks
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import OutcomeAck
from app.jobs.dispatcher import execute_job
from app.models import CollectedItem, Job
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskPlanBinding, TaskRun, TaskTrigger
from app.services.monitoring.collector import ContentCollector
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import handle_task_run
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, observed_sql

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _schedule(source_id, *, dynamic=False):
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
    if dynamic:
        social = draft["social_plan"]
        del social["source_ids"]
        social["source_scope"] = "all"
        draft["steps"] = [{"name": "read_posts", "operation": "social.collect"}]
        draft["trigger"] = social["trigger"]
    preview = await work_tasks.work_task_preview(task_id, draft)
    assert preview["runnable"] and not preview["payer_required"]
    # A full graph is already publishable. Preview returns a replacement
    # graph only when it expanded the selected-source draft.
    saved = await work_tasks.work_task_publish(
        task_id, preview["task_version"], draft if dynamic else preview["execution_plan"]
    )
    armed = await work_tasks.work_task_schedule(task_id, True, saved["revision"], saved["task_version"])
    assert armed["enabled"]
    async with async_session_maker() as db:
        binding = (await db.scalars(select(TaskPlanBinding).filter_by(task_id=task_id))).one_or_none()
        trigger = (await db.scalars(select(TaskTrigger).filter_by(task_id=task_id))).one()
        if dynamic:
            assert binding is None
        else:
            assert binding.source_id == source_id and binding.revision == saved["revision"]
        assert not await db.scalar(select(TaskRun.id).filter_by(task_id=task_id))
    return trigger


async def _claim(trigger):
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
    return run, claim


async def _execute(trigger):
    run, claim = await _claim(trigger)
    outcome = await execute_job(claim, handle_task_run)
    assert outcome.acknowledgement == OutcomeAck.DONE and not outcome.notification_projection_failed
    with tenant_scope(run.tenant_id):
        assert (await task_trigger_service.tick(run.tenant_id, run.occurrence_at))["enqueued"] == 0
    return run


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
async def test_selected_collection_without_schedule_storage(workspace, vk_sources, monkeypatch):
    async def stage(source, *, run_id, **kwargs):
        digest = sha256(f"native-{source.id}".encode()).hexdigest()
        async with async_session_maker() as db, db.begin():
            db.add(
                CollectedItem(
                    tenant_id=source.tenant_id,
                    source_id=source.id,
                    platform="vk",
                    external_id=f"native-{source.id}",
                    content_hash=digest,
                    published_at=trigger.next_due_at - timedelta(hours=1),
                    run_id=run_id,
                )
            )
        return {"staged": 1, "content_hashes": [digest]}

    collect = AsyncMock(side_effect=stage)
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
                (item,) = result["items"]
                assert item["kind"] == "collected" and item["source_id"] == vk_sources[0]
                async with async_session_maker() as db:
                    stored = await db.get(CollectedItem, item["id"])
                    assert stored.tenant_id == run.tenant_id and stored.run_id == run.job_id
                assert result["sources"] == [
                    {"source_id": vk_sources[0], "staged_items": 1},
                    {"source_id": vk_sources[0], "status": "done", "count": 1},
                ]
                (receipt,) = history["items"]
                assert receipt["run_id"] == run.id and receipt["status"] == "done"
            assert not imports
            assert sql and not any(
                re.search(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+["\w.]*agent_task(?:s|_sources)\b', s, re.I) for s in sql
            )
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
@pytest.mark.parametrize("stop", ["cancel", "stale"])
async def test_running_collection_cannot_replay_after_stop(workspace, vk_sources, stop):
    try:
        async with committed_contraction():
            with workspace.scope():
                trigger = await _schedule(vk_sources[0])
            run, claim = await _claim(trigger)
            if stop == "cancel":
                with workspace.scope():
                    first = await work_tasks.work_task_cancel_run(run.task_id, run.id)
                    assert first["status"] == "cancelled"
                    assert await work_tasks.work_task_cancel_run(run.task_id, run.id) == first
                expected = "cancelled"
            else:
                async with async_session_maker() as db, db.begin():
                    (await db.get(Job, claim.id)).locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
                with tenant_scope(run.tenant_id):
                    assert await JobManager().reap_stale(timeout_minutes=30) == 1
                expected = "unknown"
            with tenant_scope(run.tenant_id):
                assert (await task_trigger_service.tick(run.tenant_id, run.occurrence_at))["enqueued"] == 0
            assert await JobManager.claim_job(claim.id, now=run.occurrence_at) is None
            with workspace.scope():
                (receipt,) = (await work_tasks.work_task_runs(run.task_id))["items"]
                assert receipt["status"] == expected and receipt["run_id"] == run.id
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
@pytest.mark.parametrize("dynamic", [False, True])
async def test_admitted_source_blocks_detached_work_until_stopped(workspace, vk_sources, dynamic):
    from app.jobs.source_activity import SourceJobBusy
    from app.models import Source
    from app.services.task_run_admission import task_run_service

    source_id, foreign = vk_sources
    manager = JobManager()
    try:
        async with committed_contraction():
            with workspace.scope():
                trigger = await _schedule(source_id, dynamic=dynamic)
                receipt = await task_run_service.admit_manual(
                    trigger.task_id, expected_revision=trigger.revision, request_key="occupancy"
                )
                async with async_session_maker() as db, db.begin():
                    source = await db.get(Source, source_id)
                    other = Source(
                        tenant_id=source.tenant_id,
                        platform_id=source.platform_id,
                        name="Another group",
                        external_id="102",
                        source_type=source.source_type,
                        is_active=True,
                    )
                    db.add(other)
                with observed_schedule_imports() as imports:
                    assert await manager.source_activity(source_id) == {"collect": True, "analyze": False}
                    for free in (other.id, foreign):
                        assert not any((await manager.source_activity(free)).values())
                    with workspace.scope(1):
                        assert not any((await manager.source_activity(source_id)).values())
                    assert await manager.claim_job(receipt.job_id) is not None
                    for kind in ("collect", "analyze"):
                        with pytest.raises(SourceJobBusy) as caught:
                            await manager.admit_source_job(kind, {"source_ids": [source_id]})
                        assert caught.value.job.id == receipt.job_id
                    free_job = await manager.admit_source_job("analyze", {"source_ids": [other.id]})
                    assert free_job.status == "pending"
                    await task_run_service.cancel_run(trigger.task_id, receipt.run_id)
                    assert not any((await manager.source_activity(source_id)).values())
                    next_job = await manager.admit_source_job("analyze", {"source_ids": [source_id]})
                    assert next_job.status == "pending"
                assert not imports
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
async def test_queued_source_work_defers_native_occurrence_without_consuming_it(workspace, vk_sources):
    from fastapi import HTTPException

    from app.api.v2 import tasks as api
    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
    from app.web.task_surface import _run_error

    manager = JobManager()
    try:
        async with committed_contraction():
            with workspace.scope():
                trigger = await _schedule(vk_sources[0])
                blocker = await manager.admit_source_job("analyze", {"source_ids": [vk_sources[0]]})
                with pytest.raises(TaskRunAdmissionError, match="source_busy"):
                    await task_run_service.admit_manual(
                        trigger.task_id, expected_revision=trigger.revision, request_key="conflict"
                    )
                with pytest.raises(HTTPException) as conflict:
                    await api.run_task(trigger.task_id, "api", expected_revision=trigger.revision)
                assert conflict.value.status_code == 409 and conflict.value.detail == "source_busy"
                reply = await work_tasks.work_task_run(trigger.task_id, "agent", trigger.revision)
                assert reply == {
                    "code": "source_busy",
                    "error": "Try again when source collection or analysis finishes.",
                }
                failure = _run_error(reply["code"], trigger.task_id)
                assert failure["title"] == "Источник уже обрабатывается"
                assert "повторите запуск" in failure["hint"]
            with tenant_scope(trigger.tenant_id):
                stats = await task_trigger_service.tick(trigger.tenant_id, trigger.next_due_at)
                assert stats["enqueued"] == stats["failed"] == 0
                async with async_session_maker() as db:
                    cursor = await db.get(TaskTrigger, trigger.id)
                    assert cursor.enabled and cursor.next_due_at == trigger.next_due_at
                    assert not await db.scalar(select(TaskRun.id).filter_by(task_id=trigger.task_id))
                assert await manager.cancel_pending(blocker.id)
            run, job = await _claim(trigger)
            assert run.occurrence_at == trigger.next_due_at and job.id != blocker.id
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires disposable contraction clone")
async def test_concurrent_manual_and_detached_admission_has_one_winner(workspace, vk_sources):
    from app.jobs.source_activity import SourceJobBusy
    from app.services.task_run_admission import TaskRunAdmissionError, task_run_service

    try:
        async with committed_contraction():
            with workspace.scope():
                trigger = await _schedule(vk_sources[0])
                native, detached = await asyncio.gather(
                    task_run_service.admit_manual(
                        trigger.task_id, expected_revision=trigger.revision, request_key="race"
                    ),
                    JobManager().admit_source_job("collect", {"source_ids": [vk_sources[0]]}),
                    return_exceptions=True,
                )
                async with async_session_maker() as db:
                    (job,) = (await db.scalars(select(Job).filter_by(tenant_id=trigger.tenant_id))).all()
                    assert job.status == "pending"
                    if isinstance(native, TaskRunAdmissionError):
                        assert native.code == "source_busy"
                        assert job.id == detached.id and job.job_type == "collect"
                        assert not await db.scalar(select(TaskRun.id).filter_by(task_id=trigger.task_id))
                    else:
                        assert isinstance(detached, SourceJobBusy)
                        assert job.id == native.job_id == detached.job.id
                        assert job.task_run_id == native.run_id
    finally:
        await purge_tenant_audit_events(workspace.tenants[0].id)
