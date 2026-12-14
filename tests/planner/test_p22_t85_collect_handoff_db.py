"""Private handoff from a selected-source cron to a native scheduled revision."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import AgentTask, Job
from app.models.billing.billing import PersonalBillingAccount
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
from app.models.planner import LegacyTaskId, Task, TaskRun, TaskTrigger
from app.services.billing.payer import (
    configure_current_personal_account,
    consent_current_user_as_task_payer,
    resolve_scheduled_task_payer,
)
from app.services.execution_plan_contracts import Binding, ExecutionPlanError, map_social_plan
from app.services.monitoring.collector import ContentCollector
from app.services.planner.canonical_tasks import CreateTask
from app.services.planner.legacy_migration import (
    LegacyMappingConflict,
    _agent_source_ids,
    compatibility_writer,
    project_legacy_task,
)
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_creation import create_task_with_sources, prepare_task_plan_create
from app.services.task_execution_plans import execution_plan_service
from app.services.task_plans import read_saved_task_plan
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.task_run_triggers import task_trigger_service
from app.tasks.cron import next_run_at
from app.tasks.runner import tick_tenant
from scripts.rehearse_task_fence import _check_target
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.payer_cleanup import purge_task_payer_consents

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def drill(workspace, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("schedule transfer requires private t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
    yield
    await purge_tenant_audit_events(workspace.tenants[0].id)
    await purge_task_payer_consents(workspace.tenants[0].id)
    async with async_session_maker() as db, db.begin():
        await db.execute(delete(PersonalBillingAccount).where(PersonalBillingAccount.user_id == workspace.user.id))


async def _switch(workspace, source_id):
    tenant = workspace.tenants[0].id
    zone = "Europe/Kirov"
    cron = f"0 {(datetime.now(ZoneInfo(zone)).hour + 2) % 24} * * *"
    pin = {"mode": "api"}
    prepared = prepare_task_plan_create(
        {},
        {
            "source_scope": "selected",
            "source_ids": [source_id],
            "vk_access": pin,
            "trigger": {"type": "schedule", "cron": cron, "timezone": zone},
        },
        job_type="collect",
    )
    due = next_run_at(cron, zone, after=datetime.now(timezone.utc))
    schedule = await create_task_with_sources(
        task_values=dict(
            name="Synthetic collection",
            job_type="collect",
            cron_expr=cron,
            payload=prepared.payload,
            is_active=True,
            next_run_at=due,
        ),
        source_ids=[source_id],
        tenant_id=tenant,
    )
    await configure_current_personal_account("5")
    with pytest.raises(PersonalBillingUnavailable, match="consent"):
        await resolve_scheduled_task_payer(task_id=schedule.id, tenant_id=tenant)
    await consent_current_user_as_task_payer(schedule.id)
    await AgentTask.objects.update_by_id(schedule.id, name="Edited collection")
    projection = await project_legacy_task(tenant, "agent", schedule.id)
    assert projection.title == "Edited collection"
    async with async_session_maker() as db, db.begin():
        await JobManager.lock_source_admission(db, tenant)
        row = await db.get(AgentTask, schedule.id, with_for_update=True)
        alias = await db.scalar(
            select(LegacyTaskId)
            .filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=row.id)
            .with_for_update()
        )
        task = await db.get(Task, projection.id, with_for_update=True)
        assert alias.task_id == task.id and not alias.details["attached"]
        assert task.owner_user_id == workspace.user.id and task.recurrence_source == "legacy_agent"
        assert task.version == projection.version and task.title_encrypted == row.name
        assert row.next_run_at == due and row.payload == prepared.payload
        linked = await _agent_source_ids(db, row)
        saved = read_saved_task_plan(row.payload)
        assert linked == alias.details["source_ids"] == list(saved.source_ids) == [source_id]
        assert saved.vk_access.to_dict() == pin
        plan = map_social_plan(
            row.payload,
            job_type=row.job_type,
            bindings=(
                Binding(
                    name="vk", capability="vk.posts.read", resource_id=linked[0], vk_access=saved.vk_access.to_dict()
                ),
            ),
        )
        assert plan.trigger.cron == row.cron_expr and plan.trigger.timezone == zone
        original_template = task.series_template_encrypted
        template = CreateTask.model_validate(projection.model_dump(include=set(CreateTask.model_fields)))
        row.is_active, row.next_run_at = False, None
        await db.flush()
        await compatibility_writer.refresh_agent(db, row)
        task.recurrence_source, task.series_template_encrypted = "planner", template.model_dump_json()
        await db.flush()
        revision = await execution_plan_service.publish(
            task.id, projection.version, plan.model_dump_json(), session=db, require_runnable=True
        )
        armed = await task_trigger_service.configure(
            task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True, session=db
        )
        assert armed.next_due_at == due
        alias.details = {**alias.details, "execution_owner": "task_trigger"}
    return schedule.id, armed, original_template


async def test_stale_legacy_writer_cannot_resume_transferred_collect(drill, workspace, vk_sources):
    with workspace.scope():
        schedule_id, armed, _ = await _switch(workspace, vk_sources[0])
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await AgentTask.objects._admit_task_run(
                schedule_id, now=armed.next_due_at, initiated_by_user_id=workspace.user.id, timezone_name="UTC"
            )
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await AgentTask.objects.update_by_id(schedule_id, is_active=True)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await AgentTask.objects.set_sources(schedule_id, [])
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await AgentTask.objects.update(is_active=True)
        with pytest.raises(LegacyMappingConflict, match="execution_transferred"):
            await AgentTask.objects.delete_by_id(schedule_id)
        row = await AgentTask.objects.get(id=schedule_id)
        assert not row.is_active and row.next_run_at is None


async def test_collect_new_only_execution_and_reversal(drill, workspace, vk_sources, monkeypatch):
    tenant = workspace.tenants[0].id
    collect = AsyncMock(return_value={"staged": 0, "content_hashes": []})
    monkeypatch.setattr(ContentCollector, "collect_from_source", collect)
    with workspace.scope():
        schedule_id, armed, template = await _switch(workspace, vk_sources[0])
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
    claimed = await JobManager.claim_job(job.id, now=armed.next_due_at)
    assert claimed is not None
    outcome = await _execute_claimed(claimed)
    assert outcome["status"] == "done"
    collect.assert_awaited_once()
    assert collect.await_args.args[0].id == vk_sources[0]

    with tenant_scope(tenant):
        payer = await resolve_scheduled_task_payer(task_id=schedule_id, tenant_id=tenant)
        assert payer.user_id == workspace.user.id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            await JobManager.lock_source_admission(db, tenant)
            row = await db.get(AgentTask, schedule_id, with_for_update=True)
            alias = await db.scalar(
                select(LegacyTaskId)
                .filter_by(tenant_id=tenant, legacy_namespace="agent", legacy_id=row.id)
                .with_for_update()
            )
            task = await db.get(Task, armed.task_id, with_for_update=True)
            trigger = await db.get(TaskTrigger, armed.trigger_id, with_for_update=True)
            assert (await db.get(TaskRun, run.id)).status == "done"
            cursor = trigger.next_due_at
            assert cursor > armed.next_due_at
            await task_trigger_service.configure(
                task.id, revision=armed.revision, expected_version=task.version, enabled=False, session=db
            )
            task.recurrence_source, task.series_template_encrypted = "legacy_agent", template
            task.status = "todo"
            alias.details = {k: v for k, v in alias.details.items() if k != "execution_owner"}
            row.is_active, row.next_run_at = True, cursor
            await db.flush()
            await compatibility_writer.refresh_agent(db, row)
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
