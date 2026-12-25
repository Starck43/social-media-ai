"""Synthetic billing references in a rolled-back transaction. No provider calls."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import Job, PersonalBillingAccount, TaskBillingPayer
from app.models.llm.llm_attempt import LLMAttempt
from scripts.inspect_task_billing import _counts, billing_review
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import contract_schedules, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_scope_and_reversal(workspace):
    tenant, other = (item.id for item in workspace.tenants)
    now = datetime.now(timezone.utc)
    user = workspace.user.id
    with workspace.scope():
        with pytest.raises(ValueError, match="invalid scope"):
            await billing_review(other)
        before = await billing_review(tenant)
        assert before["schema_routine_matches"] >= 4
        async with async_session_maker() as db:
            task = AgentTask(tenant_id=tenant, name="Synthetic", cron_expr="0 8 * * *", job_type="collect")
            db.add(task)
            db.add(
                PersonalBillingAccount(
                    user_id=user, configured_at=now, daily_limit_usd=1, policy_version="personal-daily-cap-v1"
                )
            )
            await db.flush()
            job = Job(tenant_id=tenant, agent_task_id=task.id, job_type="collect", status="done", run_at=now)
            db.add(job)
            db.add(
                TaskBillingPayer(
                    tenant_id=tenant,
                    agent_task_id=task.id,
                    payer_user_id=user,
                    consented_by_user_id=user,
                    consent_version=1,
                )
            )
            await db.flush()
            for i, (ref, job_id) in enumerate(((task.id, job.id), (None, job.id), (-1, job.id), (None, -1))):
                db.add(
                    LLMAttempt(
                        tenant_id=tenant,
                        agent_task_id=ref,
                        job_id=job_id,
                        attempt_key=str(i) * 64,
                        purpose="analysis",
                        stage="text_analysis",
                        outcome="unknown",
                        cost_certainty="not_dispatched",
                    )
                )
            await db.flush()
            counts = await _counts(db, tenant)
            assert counts["llm_attempts"] == dict(
                direct=2, unresolved_direct=1, via_job_only=1, conflicting=1, unresolved_job=1
            )
            assert counts["task_billing_payers"] == dict(direct=1, unresolved_direct=0)
            with workspace.scope(1):
                assert all(not any(row.values()) for row in (await _counts(db, other)).values())
            await db.execute(delete(AgentTask).where(AgentTask.id == task.id))
            retained = await _counts(db, tenant)
            assert retained["task_billing_payers"] == dict(direct=1, unresolved_direct=1)
            assert retained["llm_attempts"]["unresolved_direct"] == 2
            if settings.DB_SCHEMA == "t12_drill":
                point = await db.begin_nested()
                await contract_schedules(db)
                assert await _counts(db, tenant) == retained
                with workspace.scope(1):
                    assert all(not any(row.values()) for row in (await _counts(db, other)).values())
                await point.rollback()
                assert await _counts(db, tenant) == retained
            await db.rollback()
        assert await billing_review(tenant) == before


async def test_billing_review_requires_proof_before_skipping_aliases(workspace):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("requires private t12_drill")
    tenant, other = (item.id for item in workspace.tenants)
    with workspace.scope():
        before = await billing_review(tenant)
        async with without_schedules():
            with pytest.raises(ValueError, match="invalid scope"):
                await billing_review(other)
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await billing_review(tenant)
        async with without_schedules(seal=True):
            assert await billing_review(tenant) == before
        assert await billing_review(tenant) == before
