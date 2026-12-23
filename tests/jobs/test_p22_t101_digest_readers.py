"""Read-only delivery center across private contraction and a reversible alias move."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import TenantContextError, tenant_scope
from app.models import AgentTask, DigestRun, DigestSubscription, Job, TenantChannel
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
from tests.jobs.test_p22_t98_native_digest_db import DUE, LATE, NEXT, _dispatch, _stored
from tests.jobs.test_p22_t98_native_digest_db import isolated_target as isolated_target
from tests.jobs.test_p22_t98_native_digest_db import native as native
from tests.shared.maintenance_storage import contract_schedules, without_schedules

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
