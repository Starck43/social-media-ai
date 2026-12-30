"""Real PostgreSQL subscription lifecycle; only model/transport calls are mocked."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import AIAnalytics, DigestRun, DigestSubscription, DigestSubscriptionBatch, Job
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.digest import subscriptions as module
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.types import ActionType
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_delivery import configure_subscription
from tests.shared.legacy_enqueue import enqueue_legacy_job, tick_tenant
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
async def expire_owned_admission_audit(workspace, monkeypatch):
    # Only the historical fixture exercises the delivery protocol behind the T101 hold.
    monkeypatch.setattr("app.tasks.schedule_storage.PAUSED_DELIVERY_JOBS", frozenset())
    # The real scheduler writes immutable admission evidence. Expire only this
    # fixture's workspaces through the existing retention lane before the parent
    # workspace fixture deletes them.
    yield
    from app.models.managers.action_audit_event_manager import ActionAuditEventManager

    for tenant in workspace.tenants:
        with tenant_scope(tenant.id):
            while await ActionAuditEventManager().delete_expired(now=datetime.now(timezone.utc) + timedelta(days=3660)):
                pass


async def prepare(workspace, vk_sources, *, analyses=True):
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Subscription task"))
        revision = await execution_plan_service.publish(task.id, task.version, _vk_collect(vk_sources[0]))
        receipt = await task_run_service.admit_manual(
            task.id, expected_revision=revision.revision, request_key="initial"
        )
        async with async_session_maker() as session, session.begin():
            subscription = await configure_subscription(session, task.id, "day", timezone_name="UTC")
            sid, schedule_id = subscription.id, subscription.schedule_id
    async with async_session_maker() as session, session.begin():
        run = await session.get(TaskRun, receipt.run_id)
        run.status = "done"
        await session.delete(await session.get(Job, receipt.job_id))
        if analyses:
            row = AIAnalytics(
                tenant_id=workspace.tenants[0].id,
                source_id=vk_sources[0],
                summary_data={"summary": "Saved upstream analysis"},
            )
            session.add(row)
            await session.flush()
            run.result = {"artifacts": {"analyze": [{"kind": "analysis", "id": row.id, "source_ids": [vk_sources[0]]}]}}
        else:
            row = None
    return SimpleNamespace(
        task=task, sid=sid, schedule_id=schedule_id, analysis_id=row.id if row else None, run_id=receipt.run_id
    )


@pytest.fixture
async def delivery(workspace, monkeypatch):
    from app.channels import registry
    from app.models import TenantChannel
    from app.services.digest import builder

    async with async_session_maker() as session, session.begin():
        session.add(
            TenantChannel(
                tenant_id=workspace.tenants[0].id,
                channel="telegram",
                chat_id="subscription-synthetic",
                is_active=True,
                is_digest_target=True,
            )
        )
    send = AsyncMock(return_value={"outcome": "sent", "message_id": "synthetic-message"})
    channel = SimpleNamespace(send_part=send)
    monkeypatch.setattr(registry, "get_channel", lambda name: channel if name == "telegram" else None)
    summary = AsyncMock(return_value=(None, {"cost": None}))
    monkeypatch.setattr(builder, "_summarize", summary)
    return SimpleNamespace(send=send, summary=summary)


async def execute(workspace, prepared, *, tomorrow=False):
    with tenant_scope(workspace.tenants[0].id):
        job = await enqueue_legacy_job(
            module.JOB_TYPE, payload={"subscription_id": -1}, agent_task_id=prepared.schedule_id
        )
    if tomorrow:
        async with async_session_maker() as session, session.begin():
            stored = await session.get(Job, job.id)
            stored.created_at += timedelta(days=1)
    claimed = await JobManager.claim_job(job.id)
    assert claimed is not None
    outcome = await _execute_claimed(claimed)
    return outcome.get("result") or outcome


async def test_lifecycle_reuses_one_subscription_without_scenario_or_plan_step(workspace, vk_sources):
    prepared = await prepare(workspace, vk_sources)
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            sub = await module.configure(session, prepared.task.id, "no", timezone_name="UTC")
            assert not sub.is_active
            schedule = await session.get(AgentTask, sub.schedule_id)
            assert not schedule.is_active and schedule.next_run_at is None
        async with async_session_maker() as session, session.begin():
            sub = await configure_subscription(session, prepared.task.id, "month", timezone_name="UTC")
            assert sub.id == prepared.sid and sub.is_active
            schedule = await session.get(AgentTask, sub.schedule_id)
            assert schedule.cron_expr == module.PRESETS["month"] and schedule.next_run_at is not None
        async with async_session_maker() as session:
            assert (await module.for_task(session, prepared.task.id)).id == prepared.sid


async def test_tenant_and_permission_isolation(workspace, vk_sources):
    prepared = await prepare(workspace, vk_sources)
    with workspace.scope(1):
        async with async_session_maker() as session, session.begin():
            with pytest.raises(PlannerUnavailable):
                await configure_subscription(session, prepared.task.id, "week", timezone_name="UTC")
        async with async_session_maker() as session:
            with pytest.raises(PlannerUnavailable):
                await module.for_task(session, prepared.task.id)
    with workspace.scope(grants=workspace_grants("owner") - {("digestrun", ActionType.CREATE)}):
        async with async_session_maker() as session, session.begin():
            with pytest.raises(PermissionError, match="digest_create_denied"):
                await configure_subscription(session, prepared.task.id, "week", timezone_name="UTC")
    with workspace.scope(grants=workspace_grants("owner") - {("digestrun", ActionType.VIEW)}):
        async with async_session_maker() as session:
            assert await module.for_task(session, prepared.task.id) is None


async def test_delivery_watermark_and_overlapping_run_identity(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    result = await execute(workspace, prepared)
    assert result["status"] == "sent"
    delivery.send.assert_awaited_once()
    delivery.summary.assert_awaited_once()
    assert "Saved upstream analysis" in delivery.send.await_args.args[1]
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is not None and sub.last_analysis_id == prepared.analysis_id and sub.last_error is None
        batch = await session.scalar(
            select(DigestSubscriptionBatch).where(DigestSubscriptionBatch.subscription_id == sub.id)
        )
        assert batch.status == "sent" and batch.analysis_ids == [prepared.analysis_id]
        run = await session.get(DigestRun, batch.run_id)
        assert run.status == "sent" and run.llm_cost is None
    assert (await execute(workspace, prepared))["status"] == "sent"  # same period is an idempotent receipt
    assert (await execute(workspace, prepared, tomorrow=True))["status"] == "skipped"
    delivery.send.assert_awaited_once()


async def test_empty_period_is_recorded_without_model_or_transport(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources, analyses=False)
    assert (await execute(workspace, prepared))["status"] == "skipped"
    delivery.send.assert_not_awaited()
    delivery.summary.assert_not_awaited()
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is None
        batch = await session.scalar(
            select(DigestSubscriptionBatch).where(DigestSubscriptionBatch.subscription_id == sub.id)
        )
        assert batch.status == "skipped" and batch.run_id is None


async def test_partial_delivery_resumes_only_unsent_parts_and_then_advances(workspace, vk_sources, delivery):
    from app.models import TenantChannel

    prepared = await prepare(workspace, vk_sources)
    async with async_session_maker() as session, session.begin():
        session.add(
            TenantChannel(
                tenant_id=workspace.tenants[0].id,
                channel="telegram",
                chat_id="second-synthetic",
                is_active=True,
                is_digest_target=True,
            )
        )
    delivery.send.side_effect = [
        {"outcome": "sent", "message_id": "first"},
        {"outcome": "rejected"},
        {"outcome": "sent", "message_id": "second"},
    ]
    await execute(workspace, prepared)
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is None and sub.last_error
    assert (await execute(workspace, prepared, tomorrow=True))["status"] == "sent"
    assert delivery.send.await_count == 3
    assert [call.args[0] for call in delivery.send.await_args_list] == [
        "subscription-synthetic",
        "second-synthetic",
        "second-synthetic",
    ]
    delivery.summary.assert_awaited_once()


async def test_uncertain_transport_is_never_replayed(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    delivery.send.return_value = {"outcome": "uncertain"}
    await execute(workspace, prepared)
    await execute(workspace, prepared, tomorrow=True)
    delivery.send.assert_awaited_once()
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is None and sub.last_error


async def test_background_tick_enqueues_once_without_web_request(workspace, vk_sources):
    prepared = await prepare(workspace, vk_sources, analyses=False)
    async with async_session_maker() as session, session.begin():
        schedule = await session.get(AgentTask, prepared.schedule_id)
        due = schedule.next_run_at
    with tenant_scope(workspace.tenants[0].id):
        first = await tick_tenant(workspace.tenants[0].id, now=due, tz="UTC")
        second = await tick_tenant(workspace.tenants[0].id, now=due, tz="UTC")
    assert first["enqueued"] == 1 and second["enqueued"] == 0
    async with async_session_maker() as session:
        jobs = list(await session.scalars(select(Job).where(Job.agent_task_id == prepared.schedule_id)))
        assert len(jobs) == 1 and jobs[0].job_type == module.JOB_TYPE


async def test_paused_subscription_blocks_queued_send(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            await module.configure(session, prepared.task.id, "no", timezone_name="UTC")
    await execute(workspace, prepared)
    delivery.send.assert_not_awaited()


async def test_history_retains_subscription_provenance(workspace, vk_sources, monkeypatch):
    from app.core.config import settings
    from app.services.task_run_history import compact_history

    prepared = await prepare(workspace, vk_sources)
    monkeypatch.setattr(settings, "TASK_RUN_HISTORY_LIMIT", 0)
    async with async_session_maker() as session, session.begin():
        await compact_history(session, workspace.tenants[0].id, prepared.task.id)
        run = await session.get(TaskRun, prepared.run_id)
        assert run.admitted_inputs_encrypted and run.result["artifacts"]


async def test_legacy_digest_failure_preserves_earlier_database_artifacts(workspace, vk_sources, monkeypatch):
    """Simulate a persisted legacy receipt; authoring new digest steps is refused."""
    from app.core.config import settings
    from app.core.pii import decrypt_pii, encrypt_pii
    from app.models import AgentScenario
    from app.services.execution_plan_contracts import ExecutionPlanError, parse_execution_plan
    from app.services.task_execution_plans import _pin_methodology

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    prepared = await prepare(workspace, vk_sources)
    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(tenant_id=workspace.tenants[0].id, name="Legacy summary", base_prompt="Summarize")
        session.add(scenario)
        await session.flush()
        run = await session.get(TaskRun, prepared.run_id)
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        plan = snapshot["plan"]
        plan.pop("social_plan", None)
        plan["steps"] = [
            plan["steps"][0],
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": [plan["steps"][0]["name"]]},
                "scenario_id": scenario.id,
            },
            {
                "name": "digest",
                "operation": "social.digest",
                "inputs": {"analysis": ["analyze"]},
                "scenario_id": scenario.id,
            },
        ]
        plan = parse_execution_plan(json.dumps(plan))
        snapshot["plan"] = plan.model_dump(mode="json")
        snapshot["methodology"] = _pin_methodology([scenario])
        run.admitted_inputs_encrypted = encrypt_pii(json.dumps(snapshot))
        run.payer_user_id = workspace.user.id
        run.result = {
            **run.result,
            "steps": {plan.steps[0].name: {"status": "done", "count": 1}, "analyze": {"status": "done", "count": 1}},
        }
        run.checkpoint_encrypted = encrypt_pii(
            json.dumps({plan.steps[0].name: [[vk_sources[0], 999]], "analyze": [[vk_sources[0], prepared.analysis_id]]})
        )
        run.status = "pending"
        job = Job(
            tenant_id=workspace.tenants[0].id,
            task_run_id=run.id,
            initiated_by_user_id=run.principal_id,
            job_type="task.execute",
            status="pending",
            payload={},
            run_at=datetime.now(timezone.utc),
        )
        session.add(job)
        await session.flush()
        run.job_id = job.id
        job_id = job.id
    with workspace.scope():
        with pytest.raises(ExecutionPlanError, match="legacy_digest_step_read_only"):
            await execution_plan_service.preview(prepared.task.id, plan.model_dump_json())
    claimed = await JobManager.claim_job(job_id)
    assert claimed is not None
    outcome = await _execute_claimed(claimed)
    assert outcome["status"] == "done" and outcome["result"]["coverage"] == "partial"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, prepared.run_id)
        assert run.status == "done" and run.result["steps"]["analyze"]["status"] == "done"
        assert run.result["steps"]["digest"]["status"] == "unavailable"
        assert run.result["steps"]["digest"]["error"] == "model_unavailable"
        assert run.result["artifacts"]["analyze"][0]["id"] == prepared.analysis_id
        assert await session.get(AIAnalytics, prepared.analysis_id) is not None


async def test_migration_refuses_downgrade_with_subscription_history(workspace, vk_sources):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    await prepare(workspace, vk_sources)
    path = (
        Path(__file__).resolve().parents[2] / "tests/fixtures/historical/versions/0167_p22t55_digest_subscriptions.py"
    )
    spec = importlib.util.spec_from_file_location("p22_t55_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def refused(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="retained history"):
                migration.downgrade()

    async with async_session_maker() as session, session.begin():
        connection = await session.connection()
        await connection.run_sync(refused)


async def test_late_older_identity_is_delivered_but_unrelated_and_foreign_analyses_are_not(
    workspace, vk_sources, delivery
):
    async with async_session_maker() as session, session.begin():
        older = AIAnalytics(
            tenant_id=workspace.tenants[0].id,
            source_id=vk_sources[0],
            analysis_fingerprint="late-old",
            summary_data={"summary": "Late linked analysis"},
        )
        unrelated = AIAnalytics(
            tenant_id=workspace.tenants[0].id,
            source_id=vk_sources[0],
            analysis_fingerprint="unrelated",
            summary_data={"summary": "Unrelated task secret"},
        )
        foreign = AIAnalytics(
            tenant_id=workspace.tenants[1].id,
            source_id=vk_sources[1],
            summary_data={"summary": "Foreign tenant secret"},
        )
        session.add_all([older, unrelated, foreign])
    prepared = await prepare(workspace, vk_sources)
    assert older.id < prepared.analysis_id
    assert (await execute(workspace, prepared))["status"] == "sent"
    async with async_session_maker() as session, session.begin():
        run = await session.get(TaskRun, prepared.run_id)
        references = run.result["artifacts"]["analyze"]
        run.result = {
            "artifacts": {
                "analyze": [
                    *references,
                    *references,
                    {"kind": "analysis", "id": older.id, "source_ids": [vk_sources[0]]},
                    {"kind": "analysis", "id": foreign.id, "source_ids": [vk_sources[1]]},
                ]
            }
        }
    assert (await execute(workspace, prepared, tomorrow=True))["status"] == "sent"
    assert delivery.send.await_count == 2
    second_content = delivery.send.await_args.args[1]
    assert "Late linked analysis" in second_content and "Saved upstream analysis" not in second_content
    assert "Unrelated task secret" not in second_content and "Foreign tenant secret" not in second_content


async def test_source_revocation_after_partial_send_blocks_remaining_parts(workspace, vk_sources, delivery):
    from app.models import Source, TenantChannel

    prepared = await prepare(workspace, vk_sources)
    async with async_session_maker() as session, session.begin():
        session.add(
            TenantChannel(
                tenant_id=workspace.tenants[0].id,
                channel="telegram",
                chat_id="remaining-synthetic",
                is_active=True,
                is_digest_target=True,
            )
        )
    delivery.send.side_effect = [{"outcome": "sent", "message_id": "first"}, {"outcome": "rejected"}]
    await execute(workspace, prepared)
    async with async_session_maker() as session, session.begin():
        source = await session.get(Source, vk_sources[0])
        source.is_active = False
    await execute(workspace, prepared, tomorrow=True)
    assert delivery.send.await_count == 2
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is None and sub.last_error


async def test_llm_failure_still_sends_saved_analysis_brief(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    delivery.summary.side_effect = RuntimeError("synthetic model outage")
    assert (await execute(workspace, prepared))["status"] == "sent"
    delivery.send.assert_awaited_once()
    delivery.summary.assert_awaited_once()
    assert "Saved upstream analysis" in delivery.send.await_args.args[1]


async def test_missing_targets_records_failure_without_advancing_watermark(workspace, vk_sources, monkeypatch):
    from app.services.digest import builder

    summarize = AsyncMock(return_value=(None, {"cost": None}))
    monkeypatch.setattr(builder, "_summarize", summarize)
    prepared = await prepare(workspace, vk_sources)
    await execute(workspace, prepared)
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert sub.last_sent_at is None and sub.last_error == "subscription_delivery_unavailable"
        run = await session.scalar(select(DigestRun).where(DigestRun.tenant_id == sub.tenant_id))
        assert run.status == "failed" and run.error == sub.last_error


@pytest.mark.parametrize("rotate_back", [False, True])
@pytest.mark.parametrize("handoff", ["before_send", "after_send"])
async def test_schedule_handoff_resumes_frozen_batch_and_rollback(
    workspace, vk_sources, delivery, monkeypatch, handoff, rotate_back
):
    from app.services.digest import job_delivery

    prepared = await prepare(workspace, vk_sources)
    publish = job_delivery.publish_checkpoint
    snapshots = []

    async def move_schedule(target_id=None):
        async with async_session_maker() as session, session.begin():
            sub = await session.get(DigestSubscription, prepared.sid, with_for_update=True)
            old = await session.get(AgentTask, sub.schedule_id, with_for_update=True)
            if target_id is None:
                target = AgentTask(
                    tenant_id=old.tenant_id,
                    name="replacement-digest",
                    job_type=old.job_type,
                    cron_expr=old.cron_expr,
                    payload={},
                )
                session.add(target)
                await session.flush()
            else:
                target = await session.get(AgentTask, target_id, with_for_update=True)
            target.next_run_at, old.next_run_at = old.next_run_at, None
            target.is_active, old.is_active = True, False
            sub.schedule_id = target.id
            return target.id

    async def rotate():
        await move_schedule()
        if rotate_back:
            await move_schedule(prepared.schedule_id)

    async def intercept(run_id, generation, alive):
        snapshots.append((run_id, generation))
        if len(snapshots) == 1 and handoff == "before_send":
            await rotate()
        result = await publish(run_id, generation, alive)
        if len(snapshots) == 1 and handoff == "after_send":
            await rotate()
        return result

    monkeypatch.setattr(job_delivery, "publish_checkpoint", intercept)
    await execute(workspace, prepared)
    assert delivery.send.await_count == int(handoff == "after_send")
    async with async_session_maker() as session:
        sub = await session.get(DigestSubscription, prepared.sid)
        assert (sub.schedule_id == prepared.schedule_id) is rotate_back
        assert sub.last_sent_at is None and sub.last_error is None
        successor = SimpleNamespace(schedule_id=sub.schedule_id)

    assert (await execute(workspace, successor))["status"] == "sent"
    assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
    if not rotate_back:
        await move_schedule(prepared.schedule_id)
    assert (await execute(workspace, prepared))["status"] == "sent"
    assert len(snapshots) == 2
    delivery.send.assert_awaited_once()
    delivery.summary.assert_awaited_once()


async def test_lost_digest_attempt_cannot_write_failure_on_the_successor(workspace, vk_sources, delivery, monkeypatch):
    from app.jobs.claim_outcomes import JobClaim
    from app.services.digest import job_delivery

    prepared = await prepare(workspace, vk_sources)
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        job = await enqueue_legacy_job(module.JOB_TYPE, agent_task_id=prepared.schedule_id)
        claim = JobClaim.capture(await JobManager.claim_job(job.id))
        monkeypatch.setattr(module, "current_claim", lambda: claim)

        async def replace_attempt(run_id, generation, alive):
            async with async_session_maker() as session, session.begin():
                stored = await session.get(Job, job.id, with_for_update=True)
                stored.attempts += 1
            raise RuntimeError("superseded")

        monkeypatch.setattr(job_delivery, "publish_checkpoint", replace_attempt)
        with pytest.raises(RuntimeError, match="superseded"):
            await module.handle_subscription({})
        async with async_session_maker() as session:
            subscription = await session.get(DigestSubscription, prepared.sid)
            batch = await session.scalar(select(DigestSubscriptionBatch).filter_by(subscription_id=prepared.sid))
            assert subscription.last_error is None and subscription.last_sent_at is None
            assert batch.status == "pending" and batch.error is None
            assert (await session.get(DigestRun, batch.run_id)).error is None
    delivery.send.assert_not_awaited()


@pytest.fixture
async def cursor_drill(workspace):
    from sqlalchemy import text

    from app.core.config import settings
    from scripts.rehearse_task_fence import _check_target
    from tests.shared import legacy_digest_handoff as drill

    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private socket-only subscription cursor rehearsal")
    async with async_session_maker() as db, db.begin():
        await _check_target(db)
        await db.execute(
            text(
                "ALTER TABLE t12_drill.agent_tasks ADD COLUMN drill_fenced boolean NOT NULL DEFAULT false "
                "CHECK (NOT drill_fenced OR (NOT is_active AND next_run_at IS NULL))"
            )
        )
        await db.execute(
            text(
                "ALTER TABLE t12_drill.digest_subscriptions ADD COLUMN drill_due timestamptz, "
                "ADD COLUMN drill_job integer REFERENCES t12_drill.jobs(id)"
            )
        )
    try:
        yield drill
    finally:
        async with async_session_maker() as db, db.begin():
            await _check_target(db)
            await db.execute(
                text("ALTER TABLE t12_drill.digest_subscriptions DROP COLUMN drill_job, DROP COLUMN drill_due")
            )
            await db.execute(text("ALTER TABLE t12_drill.agent_tasks DROP COLUMN drill_fenced"))


async def test_cursor_drill_single_admission_and_reverse_after_send(workspace, vk_sources, delivery, cursor_drill):
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.models import Tenant
    from app.models.audit.action_audit_event import ActionAuditEvent
    from app.services.digest.checkpoints import CheckpointError
    from app.tasks.cron import next_run_at, resolve_tz

    prepared = await prepare(workspace, vk_sources)
    tenant = workspace.tenants[0].id
    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with async_session_maker() as db, db.begin():
        (await db.get(AgentTask, prepared.schedule_id)).next_run_at = due
        zone = resolve_tz(await db.get(Tenant, tenant))
    with workspace.scope(grants=workspace_grants("owner") - {("agenttask", ActionType.UPDATE)}):
        with pytest.raises(PermissionError, match="handoff_denied"):
            await cursor_drill.transfer(prepared.sid)
    with workspace.scope():
        assert await cursor_drill.transfer(prepared.sid) == due
    with pytest.raises(IntegrityError):
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentTask, prepared.schedule_id)).is_active = True
    with tenant_scope(workspace.tenants[1].id):
        with pytest.raises(RuntimeError, match="active_subscription_required"):
            await cursor_drill.admit(prepared.sid, due)
    with tenant_scope(tenant):
        first, second, old = await asyncio.gather(
            cursor_drill.admit(prepared.sid, due), cursor_drill.admit(prepared.sid, due), tick_tenant(tenant, tz=zone)
        )
        assert old["enqueued"] == 0
        (job_id,) = [value for value in (first, second) if value is not None]
    with workspace.scope():
        with pytest.raises(RuntimeError, match="drain_required"):
            await cursor_drill.transfer(prepared.sid, reverse=True)
    await _execute_claimed(await JobManager.claim_job(job_id))
    async with async_session_maker() as db:
        job = await db.get(Job, job_id)
        assert job.status == "done" and job.result["status"] == "sent"
        assert (await db.scalars(select(Job.id).filter_by(tenant_id=tenant))).one() == job_id
        audit = (await db.scalars(select(ActionAuditEvent).filter_by(tenant_id=tenant, job_id=job_id))).one()
        assert audit.actor_kind == "scheduler" and audit.resource_id == str(prepared.schedule_id)
        advanced = next_run_at(module.PRESETS["day"], zone, after=job.run_at)
    async with async_session_maker() as db, db.begin():
        batch = await db.get(DigestSubscriptionBatch, job.result["batch_id"])
        generation = batch.generation
        batch.generation = "0" * 32
    with workspace.scope():
        with pytest.raises(CheckpointError):
            await cursor_drill.transfer(prepared.sid, reverse=True)
    async with async_session_maker() as db, db.begin():
        (await db.get(DigestSubscriptionBatch, job.result["batch_id"])).generation = generation
        update_due = text("UPDATE t12_drill.digest_subscriptions SET drill_due=:due WHERE id=:sid")
        await db.execute(update_due, {"due": due, "sid": prepared.sid})
    with workspace.scope():
        with pytest.raises(RuntimeError, match="occurrence_mismatch"):
            await cursor_drill.transfer(prepared.sid, reverse=True)
    async with async_session_maker() as db, db.begin():
        await db.execute(update_due, {"due": advanced, "sid": prepared.sid})
    with workspace.scope():
        assert await cursor_drill.transfer(prepared.sid, reverse=True) == advanced
    with tenant_scope(tenant):
        assert await cursor_drill.admit(prepared.sid, advanced) is None
        assert (await tick_tenant(tenant, now=job.run_at, tz=zone))["enqueued"] == 0
    async with async_session_maker() as db:
        alias = await db.get(AgentTask, prepared.schedule_id)
        assert alias.is_active and alias.next_run_at == advanced > due
    assert (await execute(workspace, prepared))["status"] == "sent"
    delivery.send.assert_awaited_once()
    delivery.summary.assert_awaited_once()


async def test_cursor_drill_refuses_uncertain_history(workspace, vk_sources, delivery, cursor_drill):
    prepared = await prepare(workspace, vk_sources)
    delivery.send.return_value = {"outcome": "uncertain"}
    await execute(workspace, prepared)
    with workspace.scope():
        with pytest.raises(RuntimeError, match="unresolved_batch|drain_required"):
            await cursor_drill.transfer(prepared.sid)
    async with async_session_maker() as db:
        alias = await db.get(AgentTask, prepared.schedule_id)
        assert alias.is_active and alias.next_run_at is not None
    delivery.send.assert_awaited_once()


async def test_cursor_drill_requires_receipt_before_first_transfer(workspace, vk_sources, delivery, cursor_drill):
    prepared = await prepare(workspace, vk_sources)
    tenant = workspace.tenants[0].id
    async with async_session_maker() as db, db.begin():
        (await db.get(AgentTask, prepared.schedule_id)).next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    with tenant_scope(tenant):
        assert (await tick_tenant(tenant))["enqueued"] == 1
    async with async_session_maker() as db:
        job_id = (await db.scalars(select(Job.id).filter_by(agent_task_id=prepared.schedule_id))).one()
        due = (await db.get(AgentTask, prepared.schedule_id)).next_run_at
    await _execute_claimed(await JobManager.claim_job(job_id))
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, job_id)
        assert job.status == "done"
        original = job.result
        job.result = {**original, "batch_id": -1}
    with workspace.scope():
        with pytest.raises(RuntimeError, match="receipt_mismatch"):
            await cursor_drill.transfer(prepared.sid)
    async with async_session_maker() as db, db.begin():
        alias = await db.get(AgentTask, prepared.schedule_id)
        assert alias.is_active and alias.next_run_at == due
        (await db.get(Job, job_id)).result = original
    with workspace.scope():
        assert await cursor_drill.transfer(prepared.sid) == due
        assert await cursor_drill.transfer(prepared.sid, reverse=True) == due
    delivery.send.assert_awaited_once()


@pytest.mark.parametrize("field,value", [("dry_run", True), ("trigger_config", {"threshold": 1})])
async def test_cursor_drill_rejects_modified_preset(workspace, vk_sources, cursor_drill, field, value):
    prepared = await prepare(workspace, vk_sources)
    async with async_session_maker() as db, db.begin():
        alias = await db.get(AgentTask, prepared.schedule_id)
        setattr(alias, field, value)
        due = alias.next_run_at
    with workspace.scope():
        with pytest.raises(RuntimeError, match="schedule_mismatch"):
            await cursor_drill.transfer(prepared.sid)
    async with async_session_maker() as db:
        alias = await db.get(AgentTask, prepared.schedule_id)
        assert alias.is_active and alias.next_run_at == due
