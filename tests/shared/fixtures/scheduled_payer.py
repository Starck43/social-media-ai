"""An isolated billing account for scheduled worker comparisons."""

from contextlib import asynccontextmanager

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import tenant_scope
from app.models import Job
from app.models.billing.billing import PersonalBillingAccount
from app.services.billing.payer import configure_current_personal_account, consent_current_user_as_task_payer
from tests.shared.legacy_enqueue import enqueue_legacy_job
from tests.shared.payer_cleanup import purge_task_payer_consents


@asynccontextmanager
async def scheduled_payer(workspace, monkeypatch):
    """Keep actor permission local to account creation. Each task still needs consent."""
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", True)
    with workspace.scope():
        account = await configure_current_personal_account("1.00")
    try:
        yield
    finally:
        await purge_task_payer_consents(workspace.tenants[0].id)
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(PersonalBillingAccount, account.id))


async def claim_scheduled_job(workspace, task, *, consent=True):
    """Claim an actual historical occurrence after the optional owner's consent."""
    assert task.tenant_id == workspace.tenants[0].id
    with tenant_scope(task.tenant_id):
        if consent:
            with workspace.scope():
                payer = await consent_current_user_as_task_payer(task.id)
                assert payer.payer_user_id == workspace.user.id
        assert get_current_user() is None
        pending = await enqueue_legacy_job(task.job_type, agent_task_id=task.id, max_attempts=3)
        job = await Job.objects.claim_job(pending.id)
        assert job is not None and job.attempts == 1 and job.initiated_by_user_id is None
        return job
