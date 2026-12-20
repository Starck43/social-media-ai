"""Synthetic billing references in a rolled-back transaction. No provider calls."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.core.database import async_session_maker
from app.models import AgentTask, Job, PersonalBillingAccount, TaskBillingPayer
from app.models.llm.llm_attempt import LLMAttempt
from scripts.inspect_task_billing import _counts, billing_review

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
            await db.rollback()
        assert await billing_review(tenant) == before
