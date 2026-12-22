"""Exercise ordinary queue expiry on a synthetic, protected delivery pair."""

from datetime import timedelta

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs.lifecycle import cleanup_terminal_job_history
from app.models import Job
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer


async def payer_snapshot(tenant, alias, owner, account_id):
    async with async_session_maker() as db:
        consent = (await db.scalars(select(TaskBillingPayer).filter_by(tenant_id=tenant, agent_task_id=alias))).one()
        account = await db.get(PersonalBillingAccount, account_id)
        assert account.is_active and account.user_id == consent.payer_user_id == consent.consented_by_user_id == owner
        return consent.id, consent.consent_version, account.id


async def expire_first_delivery(tenant, first, second):
    """Advance only the maintenance clock. Leave signed inputs and real terminal timestamps intact."""
    assert settings.DB_SCHEMA == "t98_protected_drill"
    with tenant_scope(tenant):
        async with async_session_maker() as db:
            assert await db.scalar(
                text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
            )
            earlier, later = await db.get(Job, first), await db.get(Job, second)
            assert earlier.tenant_id == later.tenant_id == tenant
            assert earlier.status == later.status == "done"
            assert earlier.finished_at < later.finished_at
            boundary = earlier.finished_at + timedelta(hours=24)
        assert await cleanup_terminal_job_history(tenant_id=tenant, now=boundary) == 0
        assert await cleanup_terminal_job_history(tenant_id=tenant, now=boundary + timedelta(microseconds=1)) == 1
        async with async_session_maker() as db:
            assert await db.get(Job, first) is None
            assert (await db.get(Job, second)).result == later.result
