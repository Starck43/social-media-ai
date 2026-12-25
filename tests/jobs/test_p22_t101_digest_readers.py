"""Read-only delivery center across private contraction and a reversible alias move."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import TenantContextError, tenant_scope
from app.models import DigestRun, DigestSubscription, Job, TenantChannel
from app.services.collection.schedule_sources import get_schedule_sources
from app.services.digest import native_custody, native_subscriptions, subscriptions
from app.services.digest.delivery_outcomes import DeliveryFailure
from app.services.digest.job_delivery import assert_legacy_allowed
from app.services.digest.snapshot_factory import create_snapshot_in_session
from app.tasks.maintenance import check_guards
from app.tasks.schedule_storage import ScheduleRetired
from app.web.digests import _center_data, _identity
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t55_digest_subscriptions_db import prepare
from tests.jobs.test_p22_t98_digest_custody_db import custody as custody
from tests.jobs.test_p22_t98_native_digest_db import DUE, LATE, NEXT, _dispatch, _stored
from tests.jobs.test_p22_t98_native_digest_db import isolated_target as isolated_target
from tests.jobs.test_p22_t98_native_digest_db import native as native
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import contract_schedules, without_schedules

# Re-export these fixtures only in this module. Their autouse guards are private to this rehearsal.
__all__ = ["custody", "delivery", "expire_owned_admission_audit", "isolated_target", "native"]
pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_empty_center_survives_physical_contraction(workspace):
    with workspace.scope():
        async with async_session_maker() as db:
            identity = await _identity(db)
            before = await _center_data(db, identity)
            assert before["subscriptions"] == before["history"] == []
            point = await db.begin_nested()
            await contract_schedules(db)
            assert await _center_data(db, identity) == before
            await point.rollback()
            assert await check_guards(db)
            assert await _center_data(db, identity) == before


async def _park_alias(db, tenant, schedule_id, *, active):
    assert db.in_nested_transaction()
    await _check_target(db)
    await db.execute(text("SET LOCAL lock_timeout = '2s'"))
    await db.execute(text("LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources IN ACCESS EXCLUSIVE MODE"))
    alias = (await db.scalars(select(AgentTask))).one()
    assert alias.id == schedule_id and alias.tenant_id == tenant
    assert alias.is_active is active
    assert (alias.next_run_at is not None) is active
    assert not await db.scalar(text("SELECT EXISTS (SELECT FROM t12_drill.agent_task_sources)"))
    await db.execute(text("CREATE SCHEMA t101_hold"))
    await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_hold"))
    await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_hold"))
    await db.execute(
        text("ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)")
    )
    assert await check_guards(db) is False


@pytest.mark.parametrize("reader", ["authority", "custody"])
async def test_native_digest_requires_alias_storage(workspace, native, reader):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, native.sid)
            assert await native_subscriptions._authority(db, sub)
            point = await db.begin_nested()
            await _park_alias(db, tenant, native.schedule_id, active=False)
            with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                if reader == "authority":
                    await native_subscriptions._authority(db, sub)
                else:
                    await native_custody._guarded_pair(db, tenant, native.sid)
            await point.rollback()
            assert await check_guards(db)
            assert await native_subscriptions._authority(db, sub)


async def test_old_digest_binding_requires_alias_storage(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            # A transient lookup key only. No claim, admission or send.
            job = Job(tenant_id=tenant, agent_task_id=prepared.schedule_id, payload={})
            before = await subscriptions._binding(db, job, lock=False)
            assert before[0].id == prepared.sid
            point = await db.begin_nested()
            await _park_alias(db, tenant, prepared.schedule_id, active=True)
            with pytest.raises(ScheduleRetired, match="retired_schedule_reference"):
                await subscriptions._binding(db, job, lock=False)
            await point.rollback()
            assert await check_guards(db)
            assert await subscriptions._binding(db, job, lock=False) == before
            delivery.send.assert_not_awaited()


async def test_subscription_receipt_survives_parked_alias_and_reversal(workspace, native, delivery):
    tenant = workspace.tenants[0].id
    with tenant_scope(tenant):
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        assert (await _dispatch(job_id))["result"]["status"] == "sent"
        batch, run = await _stored(job_id)
        assert batch.analysis_ids == [native.analysis_id] and run.agent_task_id is None
        assert run.delivery_state["targets"][0]["parts"][0]["status"] == "sent"
        delivery.send.assert_awaited_once()

    with workspace.scope():
        async with async_session_maker() as db:
            identity = await _identity(db)
            before = await _center_data(db, identity)
            (entry,) = before["subscriptions"]
            assert entry["active"] and "saved_run" not in entry
            assert entry["last_outcome"] == "sent" and entry["outcome_at"] is not None
            assert "next_run" not in entry
            assert [item["status"] for item in before["history"]] == ["sent"]

            # Keep the real non-null subscription FK by OID. Park only the one
            # settled disabled alias inside this rollback-only transaction.
            point = await db.begin_nested()
            sub = await db.get(DigestSubscription, native.sid)
            assert sub.native_last_job_id == job_id and sub.native_due_at == NEXT
            await _park_alias(db, tenant, native.schedule_id, active=False)
            parked = await _center_data(db, identity)
            # History and saved outcomes must not depend on the retired alias.
            assert parked == before

            await subscriptions.configure(db, sub.task_id, "no", timezone_name="UTC")
            assert not sub.is_active
            await db.flush()
            await point.rollback()
            assert await check_guards(db)
            assert await _center_data(db, identity) == before

    with workspace.scope(1):
        async with async_session_maker() as db:
            other = await _center_data(db, await _identity(db))
            assert other["subscriptions"] == other["history"] == []
    same, replay = await _stored(job_id)
    assert (same.id, same.generation, replay.id, replay.delivery_state) == (
        batch.id,
        batch.generation,
        run.id,
        run.delivery_state,
    )
    delivery.send.assert_awaited_once()


async def test_retired_digest_cannot_enter_legacy_builder(workspace):
    with workspace.scope():
        async with without_schedules(seal=True):
            with pytest.raises(DeliveryFailure, match="schedule_unavailable"):
                await assert_legacy_allowed(agent_task_id=17, period="day")
            await assert_legacy_allowed(agent_task_id=None, period="day")


async def test_snapshot_retirement_preserves_manual_identity(workspace):
    from uuid import uuid4

    tenant = workspace.tenants[0].id
    request = dict(content="Saved digest", period="day", period_start=DUE.date(), period_end=DUE.date())
    with workspace.scope():
        async with async_session_maker() as db:
            await _check_target(db)
            point = await db.begin_nested()
            await contract_schedules(db)
            db.add(
                TenantChannel(
                    tenant_id=tenant,
                    channel="telegram",
                    chat_id=f"snapshot-{uuid4().hex}",
                    is_active=True,
                    is_digest_target=True,
                )
            )
            await db.flush()
            with pytest.raises(TenantContextError, match="Snapshot schedule unavailable"):
                await create_snapshot_in_session(db, agent_task_id=17, **request)
            assert await db.scalar(select(DigestRun.id).filter_by(tenant_id=tenant)) is None
            ref = await create_snapshot_in_session(db, **request)
            run = await db.get(DigestRun, ref.run_id)
            assert run.tenant_id == tenant and run.agent_task_id is None
            assert run.delivery_state["generation"] == ref.generation
            await point.rollback()
            assert await check_guards(db)
            assert await db.scalar(select(DigestRun.id).filter_by(tenant_id=tenant)) is None


@pytest.mark.parametrize("identity", [True, "1", 0, -1, 2**31])
async def test_bad_digest_reference_stops_before_sql(workspace, identity):
    from app.services.digest.snapshot_factory import SnapshotError, lock_digest_schedule
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            with observed_sql() as queries, observed_schedule_imports() as imports:
                with pytest.raises(DeliveryFailure, match="schedule_unavailable"):
                    await assert_legacy_allowed(agent_task_id=identity, period="day")
                assert not await lock_digest_schedule(db, tenant, identity)
                with pytest.raises(SnapshotError, match="Invalid digest snapshot"):
                    await create_snapshot_in_session(
                        db,
                        agent_task_id=identity,
                        content="Frozen",
                        period="day",
                        period_start=DUE.date(),
                        period_end=DUE.date(),
                    )
            assert queries == [] and imports == []


async def test_digest_lock_requires_the_selected_workspace(workspace):
    from app.services.digest.snapshot_factory import lock_digest_schedule
    from tests.shared.legacy_task_creation import create_legacy_schedule
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    tenant, other = workspace.tenants
    with workspace.scope():
        schedule = await create_legacy_schedule(name="Archived", job_type="digest", cron_expr="@once", is_active=False)
        async with async_session_maker() as db:
            with observed_sql() as queries:
                assert await lock_digest_schedule(db, tenant.id, schedule.id)
            assert "FOR SHARE" in queries[-1] and "payload" not in queries[-1]
            await db.rollback()
            with workspace.scope(1):
                assert not await lock_digest_schedule(db, other.id, schedule.id)
            for scope in (workspace.scope(1), tenant_scope(tenant.id, bypass=True)):
                with scope, observed_sql() as queries, observed_schedule_imports() as imports:
                    assert not await lock_digest_schedule(db, tenant.id, schedule.id)
                assert imports == []
                assert not any("FROM t12_drill.agent_tasks" in query for query in queries)


@pytest.mark.parametrize("lock", [False, True])
async def test_digest_claim_rechecks_cached_job_before_schedule(workspace, lock):
    from sqlalchemy import update

    from app.services.digest.job_delivery import _owned_job
    from tests.shared.legacy_task_creation import create_legacy_schedule
    from tests.shared.maintenance_storage import observed_schedule_imports

    with workspace.scope():
        task = await create_legacy_schedule(name="Claim", job_type="digest", cron_expr="@once", is_active=True)
        async with async_session_maker() as db, db.begin():
            job = Job(
                tenant_id=task.tenant_id,
                agent_task_id=task.id,
                job_type="digest",
                status="running",
                run_at=DUE,
                started_at=DUE,
                attempts=1,
            )
            db.add(job)
            await db.flush()
        async with async_session_maker() as reader:
            cached = await reader.get(Job, job.id)
            assert await _owned_job(reader, cached) is cached
            async with async_session_maker() as writer, writer.begin():
                await writer.execute(update(Job).where(Job.id == job.id).values(attempts=2))
            with observed_schedule_imports() as imports, pytest.raises(DeliveryFailure, match="job_claim_lost"):
                await _owned_job(reader, cached, lock=lock)
            assert imports == [] and cached.attempts == 1
            await reader.rollback()


@pytest.mark.parametrize("field", ["id", "agent_task_id"])
async def test_digest_claim_rejects_overflow_before_lookup(workspace, field):
    from app.services.digest.job_delivery import _owned_job
    from tests.shared.maintenance_storage import observed_sql

    with workspace.scope():
        async with async_session_maker() as db:
            job = Job(
                id=7,
                tenant_id=workspace.tenants[0].id,
                job_type="digest",
                status="running",
                run_at=DUE,
                started_at=DUE,
                attempts=1,
            )
            setattr(job, field, 2**31)
            with observed_sql() as queries, pytest.raises(DeliveryFailure, match="job_claim_lost"):
                await _owned_job(db, job)
            assert queries == []


async def test_digest_claim_and_snapshot_check_different_schedule_conditions(workspace):
    from app.services.digest.job_delivery import _owned_job
    from app.services.digest.snapshot_factory import lock_digest_schedule
    from tests.shared.legacy_task_creation import create_legacy_schedule

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            for kind in ("digest", "collect"):
                task = await create_legacy_schedule(
                    session=db, name=kind, job_type=kind, cron_expr="@once", is_active=False
                )
                job = Job(
                    tenant_id=tenant,
                    agent_task_id=task.id,
                    job_type="digest",
                    status="running",
                    run_at=DUE,
                    started_at=DUE,
                    attempts=1,
                )
                db.add(job)
                await db.flush()
                assert await lock_digest_schedule(db, tenant, task.id) is (kind == "digest")
                with pytest.raises(DeliveryFailure, match="schedule_unavailable"):
                    await _owned_job(db, job)
                task.is_active = True
                await db.flush()
                if kind == "digest":
                    assert await _owned_job(db, job, lock=True) is job
                else:
                    with pytest.raises(DeliveryFailure, match="schedule_unavailable"):
                        await _owned_job(db, job)


async def test_manual_digest_after_committed_contraction_and_restoration(workspace):
    import os
    from uuid import uuid4

    from app.services.digest.job_delivery import _owned_job
    from app.services.digest.snapshot_factory import lock_digest_schedule
    from tests.shared.legacy_task_creation import create_legacy_schedule
    from tests.shared.maintenance_storage import committed_contraction, observed_schedule_imports, observed_sql

    if not os.getenv("T101_COMMIT_REHEARSAL"):
        pytest.skip("requires the named disposable clone for committed removal")
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with committed_contraction(), async_session_maker() as db:
            job = Job(tenant_id=tenant, job_type="digest", status="running", run_at=DUE, started_at=DUE, attempts=1)
            db.add_all(
                [
                    job,
                    TenantChannel(
                        tenant_id=tenant,
                        channel="telegram",
                        chat_id=f"saved-{uuid4().hex}",
                        is_active=True,
                        is_digest_target=True,
                    ),
                ]
            )
            await db.flush()
            request = dict(content="Frozen", period="day", period_start=DUE.date(), period_end=DUE.date())
            with observed_schedule_imports(managers=True) as imports, observed_sql() as queries:
                assert await _owned_job(db, job, lock=True) is job
                with pytest.raises(TenantContextError, match="Snapshot schedule unavailable"):
                    await create_snapshot_in_session(db, agent_task_id=17, **request)
                ref = await create_snapshot_in_session(db, **request)
                assert (await db.get(DigestRun, ref.run_id)).agent_task_id is None
            assert imports == []
            assert not any("FROM t12_drill.agent_tasks" in query for query in queries)
            await db.rollback()
        async with async_session_maker() as db:
            task = await create_legacy_schedule(session=db, name="Restored", job_type="digest", cron_expr="@once")
            assert await lock_digest_schedule(db, tenant, task.id)
            assert await db.get(DigestRun, ref.run_id) is None
            await db.rollback()


@pytest.mark.parametrize("changed", ["alias", "timezone"])
async def test_native_authority_sees_intervening_commit(workspace, native, delivery, changed):
    from app.models import Tenant

    with workspace.scope():
        async with async_session_maker() as reader:
            sub = await reader.get(DigestSubscription, native.sid)
            alias = await reader.get(AgentTask, native.schedule_id)
            tenant = await reader.get(Tenant, sub.tenant_id)
            assert await native_subscriptions._authority(reader, sub)
            async with async_session_maker() as writer, writer.begin():
                if changed == "alias":
                    (await writer.get(AgentTask, alias.id)).dry_run = True
                else:
                    (await writer.get(Tenant, tenant.id)).timezone = "UTC"
            assert not alias.dry_run and tenant.timezone == sub.native_timezone
            with pytest.raises(PermissionError, match="subscription_occurrence_unavailable"):
                await native_subscriptions._authority(reader, sub)
    delivery.send.assert_not_awaited()


@pytest.mark.parametrize("changed", ["subscription", "receipt"])
async def test_native_binding_rechecks_current_scope(workspace, native, delivery, changed):
    from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence

    with workspace.scope():
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        async with async_session_maker() as reader:
            job = await reader.get(Job, job_id)
            sub, _, receipt, _ = await native_subscriptions.claimed_binding(reader, job)
            async with async_session_maker() as writer, writer.begin():
                if changed == "subscription":
                    (await writer.get(DigestSubscription, native.sid)).creator_id = workspace.other_user.id
                else:
                    (await writer.get(DigestSubscriptionOccurrence, job_id)).creator_id = workspace.other_user.id
            assert receipt.creator_id == sub.creator_id == workspace.user.id
            with pytest.raises(PermissionError, match="subscription_occurrence_unavailable"):
                await native_subscriptions.claimed_binding(reader, job, lock=True)
    delivery.send.assert_not_awaited()


@pytest.mark.parametrize("changed", ["creator", "alias", "target", "payer", "holder"])
async def test_review_rechecks_locked_authority(workspace, custody, delivery, changed):
    from app.models import Tenant
    from app.models.billing.billing import PersonalBillingAccount
    from app.services.digest import protected_handoff
    from tests.jobs.test_p22_t98_digest_custody_db import BEFORE

    with workspace.scope():
        async with async_session_maker() as reader:
            sub = await reader.get(DigestSubscription, custody.sid)
            alias = await reader.get(AgentTask, custody.schedule_id)
            tenant = await reader.get(Tenant, custody.tenant)
            target = await reader.scalar(select(TenantChannel).filter_by(tenant_id=tenant.id))
            payer = await reader.get(PersonalBillingAccount, custody.account_id)
            async with async_session_maker() as writer, writer.begin():
                if changed == "creator":
                    (await writer.get(DigestSubscription, sub.id)).creator_id = workspace.other_user.id
                elif changed == "alias":
                    (await writer.get(AgentTask, alias.id)).dry_run = True
                elif changed == "holder":
                    (await writer.get(Tenant, tenant.id)).plan_holder_user_id = workspace.other_user.id
                elif changed == "payer":
                    (await writer.get(PersonalBillingAccount, payer.id)).is_active = False
                else:
                    (await writer.get(TenantChannel, target.id)).chat_id = "changed-target"
            assert sub.creator_id == tenant.plan_holder_user_id == workspace.user.id
            assert payer.is_active and not alias.dry_run and target.chat_id == "subscription-synthetic"
            if changed == "target":
                _, _, _, proof, _ = await protected_handoff._reviewable(reader, tenant.id, sub.id, BEFORE)
                assert "changed-target" in proof and "subscription-synthetic" not in proof
            else:
                with pytest.raises(PermissionError):
                    await protected_handoff._reviewable(reader, tenant.id, sub.id, BEFORE)
    delivery.send.assert_not_awaited()


async def test_review_versions_are_read_with_the_locked_rows(workspace, custody, delivery):
    from app.services.digest import protected_handoff
    from tests.jobs.test_p22_t98_digest_custody_db import BEFORE
    from tests.shared.maintenance_storage import observed_sql

    with workspace.scope():
        async with async_session_maker() as db:
            with observed_sql() as queries:
                _, alias, _, _, version = await protected_handoff._reviewable(db, custody.tenant, custody.sid, BEFORE)
            assert version == await db.scalar(
                text("SELECT xmin::text FROM t12_drill.agent_tasks WHERE id=:id"), {"id": alias.id}
            )
            for table in ("agent_tasks", "digest_subscriptions"):
                reads = [query for query in queries if f"FROM t12_drill.{table} " in query]
                # Payer resolution independently checks the schedule ID in a separate session.
                if table == "agent_tasks":
                    payer_reads = [q for q in reads if q.startswith("SELECT t12_drill.agent_tasks.id ")]
                    assert len(payer_reads) == 1
                    reads.remove(payer_reads[0])
                assert len(reads) == 1
                assert f"{table}.xmin::text" in reads[0] and "FOR UPDATE NOWAIT" in reads[0]
    delivery.send.assert_not_awaited()


@pytest.mark.parametrize("marked", [False, True])
async def test_no_subscription_resolves_no_schedule(workspace, marked):
    from app.services.digest import restored_subscriptions as restored
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    with workspace.scope():
        async with async_session_maker() as db:
            job = Job(
                tenant_id=workspace.tenants[0].id, agent_task_id=17, payload={restored.MARKER: {}} if marked else {}
            )
            with observed_schedule_imports() as imports, observed_sql() as queries:
                if marked:
                    with pytest.raises(PermissionError, match=restored.HOLD):
                        await restored.candidate(db, job)
                else:
                    assert await restored.candidate(db, job) is None
            assert imports == [] and not any("FROM t12_drill.agent_tasks" in query for query in queries)
            point = await db.begin_nested()
            await contract_schedules(db)
            with observed_schedule_imports() as imports, pytest.raises(ScheduleRetired):
                await restored.candidate(db, job)
            assert imports == []
            await point.rollback()
            assert await check_guards(db)


async def test_changed_handoff_never_falls_back_to_ordinary_binding(workspace, vk_sources, delivery):
    from app.services.digest import restored_subscriptions as restored

    case = await prepare(workspace, vk_sources)
    with workspace.scope():
        async with async_session_maker() as reader:
            job = Job(tenant_id=workspace.tenants[0].id, agent_task_id=case.schedule_id, payload={})
            sub = await reader.get(DigestSubscription, case.sid)
            assert await restored.candidate(reader, job) is None
            async with async_session_maker() as writer, writer.begin():
                (await writer.get(DigestSubscription, case.sid)).protected_handoff = {"mode": "restored"}
            assert sub.protected_handoff is None
            with pytest.raises(PermissionError, match=restored.HOLD):
                await subscriptions._binding(reader, job, lock=True)
    delivery.send.assert_not_awaited()


async def test_missing_scoped_alias_cannot_authorize_legacy_fallback(workspace, vk_sources, delivery):
    from app.services.digest import restored_subscriptions as restored
    from tests.shared.legacy_task_creation import create_legacy_schedule

    case = await prepare(workspace, vk_sources)
    with workspace.scope(1):
        foreign = await create_legacy_schedule(name="Other", job_type="digest", cron_expr="@once", is_active=False)
    with workspace.scope():
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, case.sid)
            sub.schedule_id = foreign.id
            await db.flush()
            job = Job(tenant_id=sub.tenant_id, agent_task_id=foreign.id, payload={})
            with pytest.raises(PermissionError, match=restored.HOLD):
                await subscriptions._binding(db, job, lock=True)
    delivery.send.assert_not_awaited()


@pytest.mark.parametrize("lock", [False, True])
async def test_subscription_claim_rejects_changed_initiator(workspace, native, delivery, lock):
    from app.jobs import progress
    from app.jobs.claim_outcomes import JobClaim
    from app.models.managers.job_manager import JobManager

    with workspace.scope():
        job_id = await native_subscriptions.admit_due_subscription(native.sid, DUE, now=LATE)
        claim = JobClaim.capture(await JobManager.claim_job(job_id, now=LATE))
        token = progress.bind(progress.ProgressSession(claim))
        try:
            async with async_session_maker() as reader:
                job = await subscriptions._claim(reader)
                async with async_session_maker() as writer, writer.begin():
                    (await writer.get(Job, job_id)).initiated_by_user_id = workspace.other_user.id
                assert job.initiated_by_user_id is None
                with pytest.raises(PermissionError, match="subscription_claim_lost"):
                    await subscriptions._claim(reader, lock=lock)
        finally:
            progress.unbind(token)
    delivery.send.assert_not_awaited()


async def test_damaged_guard_stops_before_restoration_lookup(workspace):
    from app.services.digest import restored_subscriptions as restored
    from tests.shared.maintenance_storage import observed_schedule_imports

    with workspace.scope():
        async with async_session_maker() as db:
            await _check_target(db)
            point = await db.begin_nested()
            await db.execute(text("ALTER TABLE t12_drill.jobs DISABLE TRIGGER maintenance_admission_fence"))
            job = Job(tenant_id=workspace.tenants[0].id, agent_task_id=17, payload={})
            with observed_schedule_imports() as imports, pytest.raises(RuntimeError, match="maintenance guard missing"):
                await restored.candidate(db, job)
            assert imports == []
            await point.rollback()
            assert await check_guards(db)


async def test_digest_review_holds_owner_without_links(workspace, custody, vk_sources, delivery):
    from app.services.digest import protected_handoff
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane
    from tests.jobs.test_p22_t98_digest_custody_db import BEFORE

    with workspace.scope():
        async with async_session_maker() as db:
            await _lane(db, workspace, vk_sources[0], owner_task_id=custody.schedule_id)
            await db.flush()
            with pytest.raises(PermissionError, match="digest_custody_non_pristine_alias"):
                await protected_handoff._reviewable(db, custody.tenant, custody.sid, BEFORE)
    delivery.send.assert_not_awaited()


@pytest.mark.parametrize(
    "kind",
    [
        "dry_run",
        "period",
        "payload",
        "link",
        "mixed_jobs",
        "mapping",
        "brief",
        "action",
        "run",
        "done",
        "manual",
        "canonical",
        "foreign_job",
    ],
)
async def test_digest_stop_and_delete_preserve_other_history(workspace, vk_sources, kind):
    from app.models import BotAction
    from app.models.notifications.morning_brief import MorningBriefWriter
    from app.models.planner.legacy import LegacyTaskId
    from app.services.commands.task_deletion import task_deletion_service
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from tests.jobs.test_p22_t56_digest_center_db import _existing_subscription
    from tests.shared.legacy_source_links import seed_source_links

    other = await prepare(workspace, vk_sources, analyses=False) if kind == "canonical" else None
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Preserve existing schedule history"))
        async with async_session_maker() as db:
            sub = await _existing_subscription(db, workspace, task.id)
            alias = await db.get(AgentTask, sub.schedule_id)
            alias.next_run_at = DUE
            if kind == "dry_run":
                alias.dry_run = True
            elif kind == "period":
                alias.cron_expr = subscriptions.PRESETS["month"]
            elif kind == "payload":
                alias.payload = {"unrelated": True}
            elif kind == "link":
                await seed_source_links(db, alias.id, [vk_sources[0]])
            elif kind == "mapping":
                db.add(
                    LegacyTaskId(
                        tenant_id=sub.tenant_id, legacy_namespace="agent", legacy_id=alias.id, resolution="unresolved"
                    )
                )
            elif kind == "brief":
                db.add(
                    MorningBriefWriter(
                        tenant_id=sub.tenant_id,
                        user_id=workspace.user.id,
                        alias_id=alias.id,
                        settings_id=1,
                        settings_revision=1,
                        definition_hash="0" * 64,
                        original_due_at=DUE,
                        writer="hold",
                        generation=1,
                    )
                )
            elif kind == "action":
                db.add(BotAction(tenant_id=sub.tenant_id, agent_task_id=alias.id))
            elif kind == "run":
                db.add(
                    DigestRun(
                        tenant_id=sub.tenant_id,
                        agent_task_id=alias.id,
                        period="day",
                        period_start=DUE.date(),
                        period_end=DUE.date(),
                        channel="inbox",
                        status="sent",
                    )
                )
            types = [subscriptions.JOB_TYPE]
            if kind == "mixed_jobs":
                types.append("collect")
            jobs = [
                Job(
                    tenant_id=sub.tenant_id,
                    agent_task_id=alias.id,
                    job_type=name,
                    status="pending",
                    payload={},
                    run_at=DUE,
                )
                for name in types
            ]
            if kind == "done":
                jobs[0].status = "done"
            elif kind == "manual":
                jobs[0].initiated_by_user_id = workspace.user.id
            elif kind == "canonical":
                jobs[0].task_run_id = other.run_id
            elif kind == "foreign_job":
                jobs[0].tenant_id = workspace.tenants[1].id
            db.add_all(jobs)
            await db.flush()
            aid, sid, ids = alias.id, sub.id, [job.id for job in jobs]
            point = await db.begin_nested()
            await subscriptions.configure(db, task.id, "no", timezone_name="UTC")
            assert not sub.is_active
            stopped = kind not in {"dry_run", "period", "payload", "mapping", "brief"}
            assert alias.is_active is not stopped and alias.next_run_at == (None if stopped else DUE)
            await point.rollback()
            preview = await task_deletion_service.preview(task.id, scope="occurrence", session=db)
            await task_deletion_service.confirm(
                task.id, scope="occurrence", confirmation=preview.confirmation, session=db
            )
            db.expire_all()
            assert await db.get(DigestSubscription, sid) is None
            retained = await db.get(AgentTask, aid)
            assert retained is not None and retained.is_active is not stopped
            assert retained.next_run_at == (None if stopped else DUE)
            assert list(await db.scalars(select(Job.id).filter_by(agent_task_id=aid).order_by(Job.id))) == ids
            if kind == "canonical":
                assert (await db.get(Job, ids[0])).task_run_id == other.run_id
            if kind == "link":
                assert await get_schedule_sources(aid, session=db) == [vk_sources[0]]


async def test_digest_stop_refreshes_alias_before_mutation(workspace, vk_sources, delivery):
    prepared = await prepare(workspace, vk_sources)
    with workspace.scope():
        async with async_session_maker() as reader:
            cached = await reader.get(AgentTask, prepared.schedule_id)
            async with async_session_maker() as writer, writer.begin():
                (await writer.get(AgentTask, cached.id)).dry_run = True
            assert not cached.dry_run
            sub = await subscriptions.configure(reader, prepared.task.id, "no", timezone_name="UTC")
            assert not sub.is_active
            await reader.flush()
            await reader.refresh(cached)
            assert cached.dry_run and cached.is_active
    delivery.send.assert_not_awaited()


async def test_digest_stop_rejects_invalid_scope_and_key_before_sql(workspace):
    from app.services.planner.tasks import PlannerUnavailable
    from tests.shared.maintenance_storage import observed_sql

    with workspace.scope():
        async with async_session_maker() as db:
            with observed_sql() as queries:
                for key in (True, 0, 2**31):
                    with pytest.raises(PlannerUnavailable):
                        await subscriptions.configure(db, key, "no", timezone_name="UTC")
                for scope in (tenant_scope(bypass=True), tenant_scope(2**31)):
                    with scope, pytest.raises(PermissionError, match="explicit_workspace_required"):
                        await subscriptions.configure(db, 1, "no", timezone_name="UTC")
            assert queries == []


async def test_digest_stop_checks_restored_proof_without_replaying(workspace, custody, delivery):
    from app.services.digest import restored_subscriptions as restored
    from tests.jobs.test_p22_t98_digest_custody_db import BEFORE, _run_explicit_native_window, move_digest_custody

    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=DUE, now=BEFORE)
    assert (await _run_explicit_native_window(custody, workspace, LATE))["status"] == "sent"
    with workspace.scope():
        await move_digest_custody(custody.sid, expected_due=NEXT, now=LATE, reverse=True)
        async with async_session_maker() as db:
            alias = await db.get(AgentTask, custody.schedule_id)
            proof = alias.payload[restored.MARKER]
            for payload in ({}, {restored.MARKER: {**proof, "signature": "broken"}}, {restored.MARKER: proof}):
                point = await db.begin_nested()
                alias.payload = payload
                await db.flush()
                sub = await subscriptions.configure(db, custody.task.id, "no", timezone_name="UTC")
                assert not sub.is_active
                valid = payload == {restored.MARKER: proof}
                assert alias.is_active is not valid and alias.next_run_at == (None if valid else NEXT)
                await point.rollback()
    delivery.send.assert_awaited_once()


async def test_native_digest_holds_new_owner_after_transfer(workspace, vk_sources, native, delivery):
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane

    with workspace.scope():
        async with async_session_maker() as db:
            sub = await db.get(DigestSubscription, native.sid)
            assert await native_subscriptions._authority(db, sub)
            await _lane(db, workspace, vk_sources[0], owner_task_id=native.schedule_id)
            await db.flush()
            with pytest.raises(PermissionError):
                await native_subscriptions._authority(db, sub)
    delivery.send.assert_not_awaited()
