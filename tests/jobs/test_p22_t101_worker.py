"""Canonical scheduler, execution and outcome identity on either side of the T85 fence."""

import asyncio
import runpy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.claim_outcomes import JobClaim, JobClaimLostError, OutcomeAck
from app.jobs.dispatcher import _execute_claimed
from app.models import Job, PersonalBillingAccount, TaskBillingPayer, TenantUser
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun, TaskTrigger
from app.services import task_run_operations
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from app.services.social import telegram_runtime_access
from app.services.social.connector_authorizations import AuthorizationUnavailable
from app.services.social.telegram_grant_access import SourceGrantSelection
from app.services.social.telegram_runtime_access import _capture_execution, _check_execution
from app.services.task_run_admission import task_run_service
from app.services.task_run_triggers import task_trigger_service
from tests.jobs.test_p22_t04_run_admission_db import _publish
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db", "tests.shared.collect_handoff")
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def provider(monkeypatch):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires the disposable socket-only T85 cluster")
    reader = MagicMock(return_value=[(42, 1, "a@example.invalid", "", "S", None, None, None)])
    monkeypatch.setattr(task_run_operations, "_read_folder", reader)
    monkeypatch.setattr(task_run_operations, "decrypt_secret", lambda _: "synthetic-password")
    return reader


async def _manual(workspace):
    task, revision, _ = await _publish(workspace)
    with workspace.scope():
        return await task_run_service.admit_manual(task.id, expected_revision=revision.revision, request_key="AG")


@pytest.mark.parametrize("change", ["missing", "before_claim", "after_claim", "mixed"])
async def test_worker_refuses_identity_drift_without_effect_or_requeue(workspace, provider, change):
    receipt = await _manual(workspace)
    if change != "after_claim":
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, receipt.job_id)
            if change == "mixed":
                legacy = AgentTask(tenant_id=job.tenant_id, name="AG", cron_expr="@once", job_type="collect")
                db.add(legacy)
                await db.flush()
                job.agent_task_id = legacy.id
            else:
                job.initiated_by_user_id = None if change == "missing" else workspace.other_user.id
    job = await JobManager.claim_job(receipt.job_id)
    if change == "after_claim":
        async with async_session_maker() as db, db.begin():
            (await db.get(Job, job.id)).initiated_by_user_id = workspace.other_user.id

    async def refuse():
        with pytest.raises(JobClaimLostError):
            try:
                await _execute_claimed(job)
            finally:
                provider.assert_not_called()
        async with async_session_maker() as db, db.begin():
            run = await db.get(TaskRun, receipt.run_id)
            assert run.status == "running" and run.result is None
            (await db.get(Job, job.id)).locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        with tenant_scope(job.tenant_id):
            assert await JobManager().reap_stale(timeout_minutes=30) == 1

    if change == "mixed":
        await refuse()
    else:
        async with without_schedules(seal=True):
            await refuse()
    async with async_session_maker() as db:
        run = await db.get(TaskRun, receipt.run_id)
        current = await db.get(Job, job.id)
        assert (current.status, current.attempts, run.status) == ("failed", 1, "unknown")
        assert run.principal_id == workspace.user.id and run.payer_user_id is None
    assert await JobManager.claim_job(job.id) is None


@pytest.mark.parametrize("change", ["job", "run", "rebind"])
async def test_finalizer_rechecks_the_admitted_pair(workspace, provider, change):
    receipt = await _manual(workspace)
    claim = JobClaim.capture(await JobManager.claim_job(receipt.job_id))
    async with without_schedules(seal=True):
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, claim.job_id)
            run = await db.get(TaskRun, receipt.run_id)
            if change == "job":
                job.initiated_by_user_id = workspace.other_user.id
            elif change == "run":
                run.principal_id = workspace.other_user.id
            else:
                # Replace both pointers with a different, otherwise consistent pair.
                run.job_id = None
                await db.flush()
                other = TaskRun(
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    revision=run.revision,
                    principal_id=run.principal_id,
                    manual_actor_id=run.manual_actor_id,
                    request_key="another",
                    fingerprint=run.fingerprint,
                    effective_at=run.effective_at,
                    admitted_inputs_encrypted=run.admitted_inputs_encrypted,
                    job_id=job.id,
                    status="running",
                )
                run.status = "unknown"
                await db.flush()
                db.add(other)
                await db.flush()
                job.task_run_id = other.id
        manager = JobManager()
        with tenant_scope(claim.tenant_id):
            retry = await manager.mark_failed(claim.job_id, "synthetic", allow_retry=True, claim=claim)
            assert retry.acknowledgement == OutcomeAck.CLAIM_LOST
            done = await manager.mark_done(claim.job_id, result={"synthetic": True}, claim=claim)
            assert done.acknowledgement == OutcomeAck.CLAIM_LOST
        async with async_session_maker() as db:
            job = await db.get(Job, claim.job_id)
            assert job.status == "running" and job.result is None and job.error is None
            assert (await db.get(TaskRun, job.task_run_id)).status == "running"
    provider.assert_not_called()


def _telegram_metadata(workspace):
    # Synthetic queued metadata only. No grant is opened or session decrypted.
    selection = SourceGrantSelection(1, workspace.tenants[0].id, 2, "synthetic", workspace.user.id, 3, 4)
    return selection, {
        "source_ids": [selection.source_id],
        "_telegram_source_grants": {str(selection.source_id): {**asdict(selection), "authorization_id": 5}},
    }


async def _claimed_collection(workspace, *, schedule=None, scheduled=False):
    selection, payload = _telegram_metadata(workspace)
    async with async_session_maker() as db, db.begin():
        job = Job(
            tenant_id=selection.tenant_id,
            initiated_by_user_id=None if scheduled else workspace.user.id,
            agent_task_id=schedule,
            job_type="collect",
            run_at=datetime.now(timezone.utc),
            payload=payload,
        )
        db.add(job)
    return selection, JobClaim.capture(await JobManager.claim_job(job.id))


async def test_telegram_metadata_pin_rechecks_run_principal(workspace, provider):
    receipt = await _manual(workspace)
    selection, payload = _telegram_metadata(workspace)
    async with async_session_maker() as db, db.begin():
        (await db.get(Job, receipt.job_id)).payload = payload
    claim = JobClaim.capture(await JobManager.claim_job(receipt.job_id))
    with workspace.scope():
        async with without_schedules(seal=True):
            with observed_schedule_imports() as imports, observed_sql() as statements:
                async with async_session_maker() as db:
                    pin = await _capture_execution(db, selection, claim)
                    assert pin.actor_id == workspace.user.id and pin.payer_account_id is None
                    await _check_execution(db, pin, lock=True)
                assert any("FROM t12_drill.task_runs" in sql and "FOR SHARE" in sql for sql in statements)
                assert imports == [] and not any("agent_tasks" in sql for sql in statements)
            async with async_session_maker() as db, db.begin():
                (await db.get(TaskRun, receipt.run_id)).principal_id = workspace.other_user.id
            async with async_session_maker() as db:
                with pytest.raises(AuthorizationUnavailable):
                    await _check_execution(db, pin, lock=True)
                with pytest.raises(AuthorizationUnavailable):
                    await _capture_execution(db, selection, claim)
    provider.assert_not_called()


async def test_telegram_taskless_collection_never_loads_schedule(workspace, provider):
    with workspace.scope():
        async with without_schedules(seal=True):
            selection, claim = await _claimed_collection(workspace)
            with observed_schedule_imports() as imports, observed_sql() as statements:
                # Execute a fresh module body without replacing the live module or its pin type.
                runpy.run_path(telegram_runtime_access.__file__)
                async with async_session_maker() as db:
                    pin = await _capture_execution(db, selection, claim)
                    assert pin.actor_id == workspace.user.id and pin.payer_account_id is None
                    await _check_execution(db, pin, lock=True)
                assert imports == []
                assert not any("agent_tasks" in sql or "task_billing_payers" in sql for sql in statements)
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["run", "payload", "grant", "owner", "generation", "rights"])
async def test_telegram_collection_rechecks_acquired_identity(workspace, provider, change):
    receipt = await _manual(workspace) if change == "run" else None
    with workspace.scope():
        async with without_schedules(seal=True):
            selection, claim = await _claimed_collection(workspace)
            async with async_session_maker() as db:
                pin = await _capture_execution(db, selection, claim)
            async with async_session_maker() as db, db.begin():
                job = await db.get(Job, claim.job_id)
                if change == "run":
                    job.task_run_id = receipt.run_id
                elif change == "payload":
                    job.payload = {**job.payload, "source_ids": [1, 2]}
                elif change == "grant":
                    binding = {**asdict(selection), "authorization_id": 6}
                    job.payload = {**job.payload, "_telegram_source_grants": {"1": binding}}
                elif change == "owner":
                    job.initiated_by_user_id = workspace.other_user.id
                elif change == "generation":
                    job.attempts += 1
                else:
                    member = await db.scalar(
                        select(TenantUser).filter_by(tenant_id=claim.tenant_id, user_id=workspace.user.id)
                    )
                    member.role_id = workspace.viewer_role
            async with async_session_maker() as db:
                with pytest.raises(AuthorizationUnavailable):
                    await _check_execution(db, pin, lock=True)
                if change == "run":
                    with pytest.raises(AuthorizationUnavailable):
                        await _capture_execution(db, selection, claim)
    provider.assert_not_called()


async def test_telegram_taskless_collection_requires_initiator(workspace, provider):
    with workspace.scope():
        async with without_schedules(seal=True):
            selection, claim = await _claimed_collection(workspace, scheduled=True)
            async with async_session_maker() as db:
                with pytest.raises(AuthorizationUnavailable):
                    await _capture_execution(db, selection, claim)
    provider.assert_not_called()


@pytest.mark.parametrize("scheduled", [False, True])
async def test_telegram_legacy_schedule_locked_once_per_check(drill, workspace, scheduled):
    with workspace.scope():
        schedule = await create_legacy_schedule(name="EN", cron_expr="@once", job_type="collect")
        if scheduled:
            account = await configure_current_personal_account("5")
            consent = await consent_current_user_as_task_payer(schedule.id)
        selection, claim = await _claimed_collection(workspace, schedule=schedule.id, scheduled=scheduled)
        async with async_session_maker() as db:
            pin = await _capture_execution(db, selection, claim)
            if scheduled:
                assert (pin.payer_consent_id, pin.payer_account_id) == (consent.id, account.id)
            else:
                assert pin.payer_consent_id is pin.payer_account_id is None
            for lock in (False, True, True):
                with observed_sql() as statements:
                    await _check_execution(db, pin, lock=lock)
                reads = [sql for sql in statements if "FROM t12_drill.agent_tasks" in sql]
                assert len(reads) == 1
                assert ("FOR SHARE" in reads[0]) is lock
                if lock:
                    tenant = next(sql for sql in statements if "FROM t12_drill.tenants" in sql)
                    assert "FOR SHARE" in tenant and statements.index(tenant) < statements.index(reads[0])
                    if scheduled:
                        payer = next(sql for sql in statements if "FROM t12_drill.task_billing_payers" in sql)
                        assert "FOR SHARE" in payer and statements.index(reads[0]) < statements.index(payer)


async def test_telegram_legacy_collection_refuses_foreign_schedule(drill, workspace):
    with workspace.scope(1):
        foreign = await create_legacy_schedule(name="EN foreign", cron_expr="@once", job_type="collect")
    with workspace.scope():
        selection, claim = await _claimed_collection(workspace, schedule=foreign.id)
        async with async_session_maker() as db:
            with pytest.raises(AuthorizationUnavailable):
                await _capture_execution(db, selection, claim)


@pytest.mark.parametrize("change", ["inactive", "newer_unconfigured"])
async def test_telegram_scheduled_pin_never_falls_back_to_old_consent(drill, workspace, change):
    with workspace.scope():
        schedule = await create_legacy_schedule(name="EN", cron_expr="@once", job_type="collect")
        account = await configure_current_personal_account("5")
        consent = await consent_current_user_as_task_payer(schedule.id)
        selection, claim = await _claimed_collection(workspace, schedule=schedule.id, scheduled=True)
        async with async_session_maker() as db:
            pin = await _capture_execution(db, selection, claim)
        # Roll back these synthetic changes after checking the write transaction.
        async with async_session_maker() as db:
            if change == "inactive":
                (await db.get(PersonalBillingAccount, account.id)).is_active = False
            else:
                # The guard requires a configured account at consent time.
                newer = PersonalBillingAccount(
                    user_id=workspace.other_user.id,
                    configured_at=account.configured_at,
                    daily_limit_usd=account.daily_limit_usd,
                    policy_version=account.policy_version,
                )
                db.add(newer)
                await db.flush()
                db.add(
                    TaskBillingPayer(
                        tenant_id=claim.tenant_id,
                        agent_task_id=schedule.id,
                        payer_user_id=newer.user_id,
                        consented_by_user_id=newer.user_id,
                        consent_version=consent.consent_version + 1,
                    )
                )
                await db.flush()
                newer.configured_at = newer.daily_limit_usd = newer.policy_version = None
            await db.flush()
            with pytest.raises(AuthorizationUnavailable):
                await _check_execution(db, pin, lock=True)


@pytest.mark.parametrize("change", ["none", "revoked", "payer", "started"])
async def test_admitted_occurrence_crosses_storage_fence_once(workspace, provider, change):
    tenant = workspace.tenants[0].id
    task, revision, _ = await _publish(workspace, scheduled=True)
    with workspace.scope():
        trigger = await task_trigger_service.configure(
            task.id, revision=revision.revision, expected_version=revision.task_version, enabled=True
        )
    due = trigger.next_due_at
    with tenant_scope(tenant):
        results = await asyncio.gather(*(task_trigger_service.tick(tenant, due) for _ in range(2)))
        assert sum(item["enqueued"] for item in results) == 1
    async with async_session_maker() as db, db.begin():
        run = (await db.scalars(select(TaskRun).filter_by(task_id=task.id))).one()
        assert run.principal_id == workspace.user.id and run.payer_user_id is None
        assert run.occurrence_at == due
        if change == "revoked":
            member = await db.scalar(select(TenantUser).filter_by(tenant_id=tenant, user_id=workspace.user.id))
            member.is_active = False
        elif change == "payer":
            run.payer_user_id = workspace.other_user.id
        elif change == "started":
            run.result = {"steps": {"read": {"status": "started"}}}
    async with without_schedules(seal=True):
        job = await JobManager.claim_job(run.job_id, now=due)
        assert job.agent_task_id is None and job.initiated_by_user_id == run.principal_id
        outcome = await _execute_claimed(job)
        if change == "none":
            provider.assert_called_once()
            assert outcome["status"] == "done"
        else:
            provider.assert_not_called()
            assert outcome["status"] == "failed"
        async with async_session_maker() as db:
            stored = await db.get(TaskRun, run.id)
            assert stored.status == outcome["status"]
            if change == "none":
                assert stored.result["coverage"] == "complete"
            else:
                assert (
                    stored.result["code"]
                    == {
                        "revoked": "task_authorization_lost",
                        "payer": "payer_unavailable",
                        "started": "task_step_outcome_requires_review",
                    }[change]
                )
    with tenant_scope(tenant):
        assert (await task_trigger_service.tick(tenant, due))["enqueued"] == 0
    async with async_session_maker() as db:
        after = (await db.scalars(select(TaskRun).filter_by(task_id=task.id))).one()
        assert (after.id, after.job_id, after.result) == (run.id, job.id, stored.result)
        assert (await db.get(TaskTrigger, trigger.trigger_id)).next_due_at > due
        assert (await db.get(Job, job.id)).attempts == 1


async def test_quarantine_never_projects_a_canonical_run_onto_a_legacy_schedule(workspace, provider):
    receipt = await _manual(workspace)
    job = await JobManager.claim_job(receipt.job_id)
    async with async_session_maker() as db, db.begin():
        legacy = AgentTask(tenant_id=job.tenant_id, name="AG", cron_expr="@once", job_type="collect")
        db.add(legacy)
        await db.flush()
        row = await db.get(Job, job.id)
        row.agent_task_id = legacy.id
        row.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
    with tenant_scope(job.tenant_id):
        assert await JobManager().reap_stale(timeout_minutes=30) == 1
    async with async_session_maker() as db:
        assert (await db.get(TaskRun, receipt.run_id)).status == "unknown"
        untouched = await db.get(AgentTask, legacy.id)
        assert untouched.last_status is None and untouched.last_error is None and untouched.last_run_at is None
    provider.assert_not_called()


@pytest.mark.parametrize("path", ["terminal", "recovery"])
@pytest.mark.parametrize("sealed", [True, False])
async def test_linked_outcome_checks_storage_before_projection(workspace, provider, path, sealed):
    from app.tasks.schedule_storage import ScheduleRetired

    now = datetime.now(timezone.utc)
    tenant = workspace.tenants[0].id
    claim = JobClaim(77, tenant, "learn", 71, 1, now)
    error, reason = (
        (ScheduleRetired, "retired_schedule_reference") if sealed else (RuntimeError, "maintenance guard missing")
    )
    with workspace.scope():
        async with without_schedules(seal=sealed, sources=sealed):
            async with async_session_maker() as db, db.begin():
                with observed_sql() as statements, observed_schedule_imports() as imports:
                    with pytest.raises(error, match=reason):
                        if path == "terminal":
                            await JobManager._write_task_outcome(db, claim, status="ok", error=None, completed_at=now)
                        else:
                            await JobManager._write_stopped_task_outcome(
                                db, tenant, 71, attempt_started_at=now, error="held", now=now
                            )
                    assert imports == []
                    assert not any("t12_drill.agent_tasks " in sql for sql in statements)
                assert await db.scalar(select(1)) == 1
    provider.assert_not_called()


@pytest.mark.parametrize("transition", ["claim", "pending", "retry_cancel", "cancel", "done", "retry", "stale"])
async def test_ordinary_job_cannot_project_a_mixed_run(workspace, provider, transition):
    receipt = await _manual(workspace)
    manager = JobManager()
    pending = transition in {"claim", "pending", "retry_cancel"}
    if not pending:
        assert await manager.claim_job(receipt.job_id) is not None
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, receipt.job_id)
        legacy = AgentTask(tenant_id=job.tenant_id, name="Other", cron_expr="@once", job_type="learn")
        db.add(legacy)
        await db.flush()
        job.job_type = "learn"
        job.agent_task_id = legacy.id
        if transition == "retry_cancel":
            job.attempts = 1
        if transition == "stale":
            job.locked_at = datetime.now(timezone.utc) - timedelta(hours=2)
        run = await db.get(TaskRun, receipt.run_id)
        assert run.job_id == job.id and job.task_run_id == run.id
        prior = (run.status, run.result, run.checkpoint_encrypted)

    with workspace.scope(), observed_schedule_imports() as imports:
        if transition == "claim":
            assert await manager.claim_job(job.id) is None
        elif transition in {"pending", "retry_cancel"}:
            assert await manager.cancel_pending(job.id) == (transition == "pending")
        elif transition == "cancel":
            assert await manager.cancel_running(JobClaim.capture(job)) is True
        elif transition == "stale":
            assert await manager.reap_stale(timeout_minutes=30) == 1
        else:
            claim = JobClaim.capture(job)
            if transition == "done":
                outcome = await manager.mark_done(job.id, result={"ignored": True}, llm_cost=2, claim=claim)
            else:
                outcome = await manager.mark_failed(job.id, "retry", allow_retry=True, claim=claim)
            assert outcome.acknowledgement == OutcomeAck.CLAIM_LOST and outcome.result is None
        assert imports == []
    async with async_session_maker() as db:
        current = await db.get(Job, job.id)
        assert current.status == ("failed" if transition in {"pending", "cancel", "stale"} else job.status)
        assert (current.attempts, current.llm_cost, current.result) == (job.attempts, job.llm_cost, job.result)
        run = await db.get(TaskRun, receipt.run_id)
        assert (run.status, run.result, run.checkpoint_encrypted) == prior
        task = await db.get(AgentTask, legacy.id)
        assert task.last_status is None and task.last_run_at is None and task.last_error is None
    provider.assert_not_called()


@pytest.mark.parametrize("change", ["actor", "claim_run"])
async def test_ordinary_settlement_keeps_exact_actor_and_run_identity(workspace, provider, change):
    from dataclasses import replace

    manager = JobManager()
    with workspace.scope():
        pending = await manager.enqueue("learn", initiated_by_user_id=workspace.user.id)
        job = await manager.claim_job(pending.id)
        claim = JobClaim.capture(job)
        if change == "actor":
            async with async_session_maker() as db, db.begin():
                (await db.get(Job, job.id)).initiated_by_user_id = workspace.other_user.id
        else:
            claim = replace(claim, task_run_id=1)
        with observed_schedule_imports() as imports:
            retry = await manager.mark_failed(job.id, "stale", allow_retry=True, claim=claim)
            done = await manager.mark_done(job.id, result={"stale": True}, llm_cost=2, claim=claim)
            assert retry.acknowledgement == done.acknowledgement == OutcomeAck.CLAIM_LOST
            assert imports == []
        live = await manager.get(id=job.id)
        assert live.status == "running" and live.result is None and live.llm_cost == job.llm_cost
        assert live.error is None and live.finished_at is None
    provider.assert_not_called()


async def test_telegram_rejects_out_of_range_claim_before_job_lookup(drill, workspace):
    from dataclasses import replace

    with workspace.scope():
        selection, claim = await _claimed_collection(workspace)
        async with async_session_maker() as db:
            with observed_sql() as statements, pytest.raises(AuthorizationUnavailable):
                await _capture_execution(db, selection, replace(claim, agent_task_id=2**31))
            assert not statements


async def test_direct_replay_cannot_detach_a_canonical_run(workspace, provider):
    receipt = await _manual(workspace)
    async with async_session_maker() as db, db.begin():
        job = await db.get(Job, receipt.job_id)
        # A drifted discriminator must not turn a canonical receipt into
        # an ordinary, independently executable replay.
        job.job_type = "learn"
        job.status = "done"
        job.result = {}
        job.payload = {}
        tenant = job.tenant_id
    with workspace.scope(), observed_schedule_imports() as imports:
        with pytest.raises(ValueError, match="из Jobs"):
            await JobManager().enqueue_replay(receipt.job_id, initiated_by_user_id=workspace.user.id)
    assert not imports
    async with async_session_maker() as db:
        assert list(await db.scalars(select(Job.id).filter_by(tenant_id=tenant))) == [receipt.job_id]
        assert (await db.get(TaskRun, receipt.run_id)).job_id == receipt.job_id
    provider.assert_not_called()


@pytest.mark.parametrize("operation", ["cancel", "replace"])
@pytest.mark.parametrize("drift", ["mixed", "principal", "terminal"])
async def test_run_commands_preserve_disputed_job_and_receipt(workspace, provider, operation, drift):
    from app.services.task_run_admission import TaskRunAdmissionError

    receipt = await _manual(workspace)
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            job = await db.get(Job, receipt.job_id)
            if drift == "mixed":
                alias = await create_legacy_schedule(session=db, name="Unrelated", job_type="learn", cron_expr="@once")
                job.agent_task_id = alias.id
            elif drift == "principal":
                job.initiated_by_user_id = workspace.other_user.id
            else:
                job.status = "done"
            expected = job.status
        with pytest.raises(TaskRunAdmissionError):
            if operation == "cancel":
                await task_run_service.cancel_run(receipt.task_id, receipt.run_id)
            else:
                await task_run_service.admit_manual(
                    receipt.task_id,
                    expected_revision=receipt.revision,
                    request_key="new",
                    replace_run_id=receipt.run_id,
                )
    async with async_session_maker() as db:
        (run,) = (await db.scalars(select(TaskRun).filter_by(task_id=receipt.task_id))).all()
        assert (run.id, run.status, run.result) == (receipt.run_id, "pending", None)
        current = await db.get(Job, receipt.job_id)
        assert current.status == expected and current.error is None
    provider.assert_not_called()


@pytest.mark.parametrize("drift", ["initiator", "run"])
async def test_claim_writes_stop_on_identity_drift_before_recovery(workspace, provider, drift):
    manager = JobManager()
    with workspace.scope():
        if drift == "run":
            receipt = await _manual(workspace)
            job = await manager.claim_job(receipt.job_id)
        else:
            pending = await manager.enqueue("analyze", initiated_by_user_id=workspace.user.id)
            job = await manager.claim_job(pending.id)
        claim = JobClaim.capture(job)
        async with async_session_maker() as db, db.begin():
            current = await db.get(Job, job.id)
            if drift == "initiator":
                current.initiated_by_user_id = workspace.other_user.id
            else:
                current.task_run_id = None
        renewed = await manager.renew_claim(claim, now=job.locked_at + timedelta(minutes=1))
        reported = await manager.record_progress(claim, {"phase": "stale"})
        saved = drift == "initiator" and await manager.record_pipeline_checkpoint(claim, {"stage": "stale"})
        assert (renewed, reported, saved) == (False, False, False)
        live = await manager.get(id=job.id)
        assert (live.status, live.locked_at, live.result) == ("running", job.locked_at, job.result)
        provider.assert_not_called()
