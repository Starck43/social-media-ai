"""Real queue and payer for historical digest delivery in an isolated workspace."""

import pytest

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs import dispatcher
from app.models import Job, TenantChannel
from app.models.billing.billing import PersonalBillingAccount
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from tests.p11_t12_audit_cleanup import purge_tenant_audit_events
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.payer_cleanup import purge_task_payer_consents


@pytest.fixture
async def digest_delivery(workspace, monkeypatch):
    tenant = workspace.tenants[0]
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    with workspace.scope():
        account = await configure_current_personal_account("1.00")
        try:
            await TenantChannel.objects.create(
                tenant_id=tenant.id, channel="telegram", chat_id="@chan", is_active=True, is_digest_target=True
            )
            yield
        finally:
            await purge_tenant_audit_events(tenant.id)
            await purge_task_payer_consents(tenant.id)
            async with async_session_maker() as db, db.begin():
                await db.delete(await db.get(PersonalBillingAccount, account.id))


async def make_schedule(**fields):
    schedule = await create_legacy_schedule(**fields)
    consent = await consent_current_user_as_task_payer(schedule.id)
    assert consent.agent_task_id == schedule.id and consent.tenant_id == schedule.tenant_id
    return schedule


async def dispatch_digest(schedule):
    """Claim only the queue entry owned by this schedule."""
    pending = await Job.objects.filter(agent_task_id=schedule.id, job_type="digest", status="pending")
    if not pending:
        return 0
    (job,) = pending
    claimed = await dispatcher.jobs.claim_job(job.id)
    assert claimed is not None and claimed.tenant_id == schedule.tenant_id
    await dispatcher._execute_claimed(claimed)
    return 1
