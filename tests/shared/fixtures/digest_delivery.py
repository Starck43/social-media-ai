"""Reviewed canonical digest subscription with a saved analysis and synthetic transport."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.dispatcher import _execute_claimed
from app.models import AIAnalytics, DigestSubscription, Job, PersonalBillingAccount, Tenant, TenantChannel
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.digest import canonical_delivery as module
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect


@pytest.fixture
async def digest_delivery(workspace, vk_sources, monkeypatch, request):
    from app.channels import registry
    from app.models.managers.action_audit_event_manager import ActionAuditEventManager
    from app.services.digest import builder

    send = AsyncMock(return_value={"outcome": "sent", "message_id": "synthetic"})
    summary = AsyncMock(return_value=(None, {"cost": None}))
    monkeypatch.setattr(
        registry, "get_channel", lambda name: SimpleNamespace(send_part=send) if name == "telegram" else None
    )
    monkeypatch.setattr(builder, "_summarize", summary)
    monkeypatch.setattr(settings, "DIGEST_CANONICAL_DELIVERY_ENABLED", True)
    tenant = workspace.tenants[0].id
    actor = workspace.user.id
    try:
        with workspace.scope():
            task = await task_service.create(CreateTask(title="Digest task"))
            revision = await execution_plan_service.publish(task.id, task.version, _vk_collect(vk_sources[0]))
            admitted = await task_run_service.admit_manual(
                task.id, expected_revision=revision.revision, request_key="initial"
            )
            async with async_session_maker() as db, db.begin():
                run = await db.get(TaskRun, admitted.run_id)
                run.status = "done"
                await db.delete(await db.get(Job, admitted.job_id))
                row = AIAnalytics(
                    tenant_id=tenant,
                    source_id=vk_sources[0],
                    analysis_fingerprint="f7-1",
                    summary_data={"summary": "Synthetic preview"},
                )
                channel = TenantChannel(
                    tenant_id=tenant, channel="telegram", chat_id="f7-synthetic", is_digest_target=True
                )
                account = PersonalBillingAccount(
                    user_id=actor,
                    daily_limit_usd=1,
                    configured_at=datetime.now(timezone.utc),
                    policy_version="personal-daily-cap-v1",
                )
                db.add_all([row, channel, account])
                await db.flush()
                run.result = {
                    "artifacts": {"analyze": [{"kind": "analysis", "id": row.id, "source_ids": [vk_sources[0]]}]}
                }
                (await db.get(Tenant, tenant)).timezone = "Europe/Kirov"
            sub = None
            if getattr(request, "param", True):
                async with async_session_maker() as db, db.begin():
                    review = await module.review_subscription(db, task.id, "day")
                async with async_session_maker() as db, db.begin():
                    sub = await module.authorize_subscription(db, task.id, "day", confirmation=review["confirmation"])
        yield SimpleNamespace(
            sid=sub.id if sub else None,
            task=task.id,
            tenant=tenant,
            due=sub.native_due_at if sub else None,
            send=send,
            account=account.id,
            channel=channel.id,
            analysis=row.id,
            run=admitted.run_id,
        )
    finally:
        summary.assert_not_awaited()
        async with async_session_maker() as db, db.begin():
            await db.execute(delete(PersonalBillingAccount).filter_by(user_id=actor))
        with tenant_scope(tenant):
            while await ActionAuditEventManager().delete_expired(now=datetime.now(timezone.utc) + timedelta(days=3660)):
                pass


async def request(data, action="preview", confirmation=None):
    async with async_session_maker() as db, db.begin():
        return await module.send_now(db, data.sid, action=action, confirmation=confirmation)


async def admit(data):
    view = await request(data)
    assert view["status"] == "preview" and "Synthetic preview" in view["content"]
    return await request(data, "confirm", view["confirmation"])


async def dispatch(data):
    async with async_session_maker() as db:
        job_id = (await db.get(DigestSubscription, data.sid)).native_last_job_id
    job = await JobManager.claim_job(job_id, now=data.due + timedelta(hours=19))
    assert job and job.agent_task_id is None and job.payload == {}
    return await _execute_claimed(job)
