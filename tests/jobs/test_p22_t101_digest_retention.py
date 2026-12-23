"""Protected digest reversal needs both terminal jobs until the signed marker commits."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import DigestRun, DigestSubscriptionBatch, Job
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import protected_handoff
from tests.jobs.test_p22_t55_digest_subscriptions_db import delivery as delivery
from tests.jobs.test_p22_t55_digest_subscriptions_db import expire_owned_admission_audit as expire_owned_admission_audit
from tests.jobs.test_p22_t98_digest_custody_db import ZONE, _execute, _state
from tests.jobs.test_p22_t98_protected_handoff_db import _due_job, _stage
from tests.jobs.test_p22_t98_protected_handoff_db import protected as protected
from tests.shared.delivery_retention import expire_first_delivery, payer_snapshot
from tests.shared.legacy_enqueue import tick_tenant

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _receipts(case, owner):
    async with async_session_maker() as db:
        slots = await db.scalars(
            select(DigestSubscriptionOccurrence)
            .filter_by(tenant_id=case.tenant, subscription_id=case.sid)
            .order_by(DigestSubscriptionOccurrence.due_at)
        )
        records = []
        for slot in slots:
            assert (slot.task_id, slot.schedule_id, slot.creator_id) == (case.task.id, case.schedule_id, owner)
            batch = await db.get(DigestSubscriptionBatch, slot.batch_id)
            run = await db.get(DigestRun, batch.run_id)
            assert batch.status == run.status == "sent"
            assert batch.period_start == batch.period_end == run.period_start == run.period_end == slot.due_at.date()
            assert run.delivery_state["targets"][0]["parts"][0]["status"] == "sent"
            records.append(
                (
                    slot.job_id,
                    slot.due_at,
                    slot.epoch,
                    batch.id,
                    batch.generation,
                    batch.analysis_ids,
                    run.id,
                    run.delivery_state,
                )
            )
        return records


@pytest.mark.parametrize("restored", [False, True])
async def test_digest_first_job_expires_at_reversal_boundary(protected, workspace, delivery, restored):
    case, owner = protected, workspace.user.id
    payer = await payer_snapshot(case.tenant, case.schedule_id, owner, case.account_id)
    generation = await _stage(case, workspace)
    first, second, third = (case.due + timedelta(days=day) for day in range(3))
    for due in (first, second):
        with tenant_scope(case.tenant):
            stats = await tick_tenant(case.tenant, now=due, tz=ZONE, protected_digest_subscription_id=case.sid)
            assert stats["enqueued"] == 1
            job = await _due_job(case.tenant)
        assert (await _execute(job, clock=due))["result"]["status"] == "sent"
    history = await _receipts(case, owner)
    assert [(row[1], row[5]) for row in history] == [(first, [case.analysis_id]), (second, [case.later[0]])]

    if restored:
        with workspace.scope():
            assert await protected_handoff.reverse(case.sid, generation=generation, now=second) == third
    await expire_first_delivery(case.tenant, history[0][0], history[1][0])
    if not restored:
        with workspace.scope(), pytest.raises(PermissionError, match="^subscription_occurrence_requires_drain$"):
            await protected_handoff.reverse(case.sid, generation=generation, now=second)
    state = await _state(case)
    assert state["identity"] == (case.sid, case.tenant, case.task.id, case.schedule_id, owner, "day")
    assert state["alias"] == (restored, third if restored else None)
    assert state["cursor"][1:] == ((None, None, None) if restored else (third, ZONE, history[1][0]))
    assert await _receipts(case, owner) == history
    with tenant_scope(case.tenant):
        assert (await tick_tenant(case.tenant, now=third, tz=ZONE))["enqueued"] == int(restored)
        successor = await _due_job(case.tenant)
        assert (await tick_tenant(case.tenant, now=third, tz=ZONE))["enqueued"] == 0
    if restored:
        async with async_session_maker() as db:
            assert (await db.get(Job, successor)).agent_task_id == case.schedule_id
        assert (await _execute(successor, clock=third))["result"]["status"] == "sent"
        current = await _receipts(case, owner)
        assert len(current) == 3 and current[:2] == history
        assert current[2][:2] == (successor, third) and current[2][5] == [case.later[1]]
    else:
        assert successor is None
    assert await payer_snapshot(case.tenant, case.schedule_id, owner, case.account_id) == payer
    assert delivery.send.await_count == (3 if restored else 2)
    delivery.summary.assert_not_awaited()
