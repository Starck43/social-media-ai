"""Read-only delivery center across private contraction and a reversible alias move."""

import pytest
from sqlalchemy import select, text

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import AgentTask, DigestSubscription
from app.services.digest import native_subscriptions
from app.tasks.maintenance import check_guards
from app.web.digests import _center_data, _identity
from scripts.rehearse_task_fence import _check_target
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t98_native_digest_db import DUE, LATE, NEXT, _dispatch, _stored
from tests.jobs.test_p22_t98_native_digest_db import isolated_target as isolated_target
from tests.jobs.test_p22_t98_native_digest_db import native as native
from tests.shared.maintenance_storage import contract_schedules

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
            await _check_target(db)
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
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            await db.execute(
                text("LOCK TABLE t12_drill.agent_tasks, t12_drill.agent_task_sources IN ACCESS EXCLUSIVE MODE")
            )
            alias = (await db.scalars(select(AgentTask))).one()
            assert alias.id == native.schedule_id and alias.tenant_id == tenant
            assert not alias.is_active and alias.next_run_at is None
            assert not await db.scalar(text("SELECT EXISTS (SELECT FROM t12_drill.agent_task_sources)"))
            sub = await db.get(DigestSubscription, native.sid)
            assert sub.native_last_job_id == job_id and sub.native_due_at == NEXT
            await db.execute(text("CREATE SCHEMA t101_hold"))
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_hold"))
            await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_hold"))
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)"
                )
            )
            assert await check_guards(db) is False
            parked = await _center_data(db, identity)
            # History and saved outcomes must not depend on the retired alias.
            assert parked == before
            from app.services.digest import subscriptions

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
