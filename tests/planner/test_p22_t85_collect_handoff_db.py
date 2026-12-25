"""Private handoff from a selected-source cron to a native scheduled revision."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _claimed_outcome, execute_job
from app.models import Job, Source
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskParticipant, TaskPlanRevision, TaskRun, TaskTrigger
from app.services.collection.schedule_sources import add_schedule_sources
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.monitoring.collector import ContentCollector
from app.services.planner.legacy_migration import (
    LegacyMappingConflict,
    _agent_fingerprint,
    compatibility_writer,
)
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.services.task_run_worker import handle_task_run
from app.tasks.schedule_commands import ScheduleCommands
from app.tasks.schedule_storage import ScheduleRetired
from scripts.rehearse_collect_handoff import reverse, switch
from tests.shared.collect_handoff import drill as drill
from tests.shared.collect_handoff import prepare_collection as _prepare
from tests.shared.collect_handoff import switch_collection as _switch
from tests.shared.legacy_admission import LegacyAdmission
from tests.shared.legacy_enqueue import tick_tenant
from tests.shared.legacy_schedules import schedule_rows
from tests.shared.legacy_source_links import LegacySourceLinks
from tests.shared.legacy_task_deletion import delete_legacy_schedule, delete_legacy_schedules
from tests.shared.legacy_task_edits import update_legacy_schedule

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_reject_drift_without_disarming_old_schedule(drill, workspace, vk_sources):
    with workspace.scope():
        schedule_id, expected = await _prepare(workspace, vk_sources[0])
        with pytest.raises(LegacyMappingConflict, match="stale_handoff"):
            await switch(schedule_id, **{**expected, "expected_version": expected["expected_version"] + 1})
        await update_legacy_schedule(schedule_id, dry_run=True)
        with pytest.raises(LegacyMappingConflict, match="stale_handoff"):
            await switch(schedule_id, **expected)
        row = await schedule_rows.get(id=schedule_id)
        with pytest.raises(LegacyMappingConflict, match="unsupported_collection"):
            await switch(schedule_id, **{**expected, "expected_fingerprint": _agent_fingerprint(row)})
        assert row.is_active and row.next_run_at is not None
        await update_legacy_schedule(schedule_id, dry_run=False, next_run_at=row.next_run_at + timedelta(minutes=1))
        changed = await schedule_rows.get(id=schedule_id)
        with pytest.raises(LegacyMappingConflict, match="cursor_drift"):
            await switch(schedule_id, **{**expected, "expected_fingerprint": _agent_fingerprint(changed)})
        assert (await schedule_rows.get(id=schedule_id)).is_active
        async with async_session_maker() as db:
            assert not await db.scalar(select(TaskTrigger.id).filter_by(task_id=expected["expected_task_id"]))
            assert not await db.scalar(
                select(TaskPlanRevision.revision).filter_by(task_id=expected["expected_task_id"])
            )


async def test_reverse_before_first_tick_requires_matching_workspace_and_owner(drill, workspace, vk_sources):
    with workspace.scope():
        schedule_id, armed = await _switch(workspace, vk_sources[0])
    with workspace.scope(1), pytest.raises(LegacyMappingConflict, match="standalone_required"):
        await reverse(schedule_id, expected_task_id=armed.task_id)
    with (
        tenant_scope(workspace.tenants[0].id),
        permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")),
    ):
        with pytest.raises(PermissionError):
            await reverse(schedule_id, expected_task_id=armed.task_id)
    with workspace.scope():
        assert await reverse(schedule_id, expected_task_id=armed.task_id) == armed.next_due_at
        assert (await schedule_rows.get(id=schedule_id)).is_active


async def test_ownership_and_source_changes_stop_transfer(drill, workspace, vk_sources, monkeypatch):
    with workspace.scope():
        schedule_id, expected = await _prepare(workspace, vk_sources[0])
        with monkeypatch.context() as context:
            context.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
            with pytest.raises(LegacyMappingConflict, match="stored_payer_required"):
                await switch(schedule_id, **expected)
        async with async_session_maker() as db, db.begin():
            source = await db.get(Source, vk_sources[0])
            source.is_active = False
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await switch(schedule_id, **expected)
        async with async_session_maker() as db, db.begin():
            source = await db.get(Source, vk_sources[0])
            source.is_active = True
            db.add(
                TaskParticipant(
                    tenant_id=workspace.tenants[0].id,
                    task_id=expected["expected_task_id"],
                    user_id=workspace.other_user.id,
                    role="watcher",
                )
            )
        with pytest.raises(LegacyMappingConflict, match="standalone_required"):
            await switch(schedule_id, **expected)
        assert (await schedule_rows.get(id=schedule_id)).is_active


@pytest.mark.usefixtures("drill")
async def test_backfill_rechecks_preloaded_alias_after_concurrent_transfer(workspace, vk_sources):
    from app.models.planner import LegacyTaskId, TaskBackfillRun
    from app.services.planner.legacy_migration import LegacyExecutionTransferred
    from scripts.backfill_legacy_tasks import legacy_backfill_service

    tenant = workspace.tenants[0].id
    with workspace.scope():
        schedule_id, expected = await _prepare(workspace, vk_sources[0])
        async with async_session_maker() as reader:
            alias = await reader.scalar(
                select(LegacyTaskId).filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=schedule_id)
            )
            armed = await switch(schedule_id, **expected)
            assert alias.details.get("execution_owner") != "task_trigger"
            run = await legacy_backfill_service.start(reader, tenant_id=tenant)
            with pytest.raises(LegacyExecutionTransferred):
                await legacy_backfill_service.process(reader, run)
            assert alias.details["execution_owner"] == "task_trigger"
            assert run.agent_cursor == 0 and not run.counts["agent"]
            await reader.rollback()
        async with async_session_maker() as db:
            assert await db.scalar(select(TaskBackfillRun).filter_by(tenant_id=tenant)) is None
        assert await reverse(schedule_id, expected_task_id=armed.task_id) == armed.next_due_at


async def test_stale_legacy_writer_cannot_resume_transferred_collect(drill, workspace, vk_sources):
    with workspace.scope():
        schedule_id, armed = await _switch(workspace, vk_sources[0])
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await LegacyAdmission()._admit_task_run(
                schedule_id, now=armed.next_due_at, initiated_by_user_id=workspace.user.id, timezone_name="UTC"
            )
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await ScheduleCommands().stop(schedule_id, is_active=True)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await LegacySourceLinks().set_sources(schedule_id, [])
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await add_schedule_sources(schedule_id, [vk_sources[0]])
        with pytest.raises(ScheduleRetired, match="retired_schedule_bulk_update"):
            await ScheduleCommands().reject_bulk_update(is_active=True)
        with pytest.raises(PermissionError, match="AgentTask"):
            await schedule_rows.filter(id=schedule_id).update(is_active=True)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await ScheduleCommands().reject_delete(schedule_id)
        with pytest.raises(ScheduleRetired, match="retired_schedule_delete"):
            await ScheduleCommands().reject_bulk_delete(id=schedule_id)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await delete_legacy_schedule(schedule_id)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await delete_legacy_schedules(id=schedule_id)
        row = await schedule_rows.get(id=schedule_id)
        assert not row.is_active and row.next_run_at is None
        async with async_session_maker() as db, db.begin():
            with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
                await compatibility_writer.delete_agent(db, row)
        assert await reverse(schedule_id, expected_task_id=armed.task_id) == armed.next_due_at
        async with async_session_maker() as db, db.begin():
            with pytest.raises(ScheduleRetired, match="retired_schedule_delete"):
                await compatibility_writer.delete_agent(db, row)
        assert (await schedule_rows.get(id=schedule_id)).is_active


async def test_collect_new_only_execution_and_reversal(drill, workspace, vk_sources, monkeypatch):
    tenant = workspace.tenants[0].id
    collect = AsyncMock(return_value={"staged": 0, "content_hashes": []})
    monkeypatch.setattr(ContentCollector, "collect_from_source", collect)
    with workspace.scope():
        schedule_id, armed = await _switch(workspace, vk_sources[0])
    with tenant_scope(tenant):
        first, second, old = await asyncio.gather(
            task_trigger_service.tick(tenant, armed.next_due_at),
            task_trigger_service.tick(tenant, armed.next_due_at),
            tick_tenant(tenant, now=armed.next_due_at, tz="UTC"),
        )
        assert first["enqueued"] + second["enqueued"] == 1 and old["enqueued"] == 0
    async with async_session_maker() as db:
        run = (await db.scalars(select(TaskRun).filter_by(tenant_id=tenant))).one()
        assert run.occurrence_at == armed.next_due_at and run.principal_id == workspace.user.id
        job = (await db.scalars(select(Job).filter_by(tenant_id=tenant))).one()
        assert job.task_run_id == run.id and job.agent_task_id is None
    with workspace.scope(), pytest.raises(LegacyMappingConflict, match="unsettled_occurrence"):
        await reverse(schedule_id, expected_task_id=armed.task_id)
    claimed = await JobManager.claim_job(job.id, now=armed.next_due_at)
    assert claimed is not None
    worker_receipt = await execute_job(claimed, handle_task_run)
    outcome = _claimed_outcome(worker_receipt)
    assert outcome["status"] == "done"
    collect.assert_awaited_once()
    assert collect.await_args.args[0].id == vk_sources[0]

    with workspace.scope():
        cursor = await reverse(schedule_id, expected_task_id=armed.task_id, worker_receipt=worker_receipt)
        assert cursor > armed.next_due_at
        assert (await task_run_service.get_receipt(run.id)).status == "done"
        with pytest.raises(ExecutionPlanError, match="plan_revision_unavailable"):
            await task_run_service.admit_manual(
                armed.task_id, expected_revision=armed.revision, request_key="late-command"
            )
    with workspace.scope(1), pytest.raises(TaskRunAdmissionError, match="run_unavailable"):
        await task_run_service.get_receipt(run.id)
    with tenant_scope(tenant):
        with permission_scope(workspace.other_user, member_grants=workspace_grants("viewer")):
            with pytest.raises(PlannerUnavailable):
                await task_run_service.get_receipt(run.id)
        assert (await tick_tenant(tenant, now=armed.next_due_at, tz="UTC"))["enqueued"] == 0
        assert (await task_trigger_service.tick(tenant, cursor))["enqueued"] == 0
        assert (await tick_tenant(tenant, now=cursor, tz="UTC"))["enqueued"] == 1
    collect.assert_awaited_once()


@pytest.mark.usefixtures("drill")
async def test_operator_fixture_cleanup_respects_transfer_and_scope(workspace, vk_sources):
    from app.core.tenant_context import current_tenant_id, is_bypass

    with workspace.scope():
        schedule_id, armed = await _switch(workspace, vk_sources[0])
    with tenant_scope(bypass=True):
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await delete_legacy_schedule(schedule_id)
        assert is_bypass() and current_tenant_id() is None
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await delete_legacy_schedules(id=schedule_id)
        assert is_bypass() and current_tenant_id() is None
        assert not await delete_legacy_schedule(2**31 - 1)
    with workspace.scope(1):
        assert not await delete_legacy_schedule(schedule_id)
    with workspace.scope():
        assert await reverse(schedule_id, expected_task_id=armed.task_id) == armed.next_due_at
        assert (await schedule_rows.get(id=schedule_id)).is_active
