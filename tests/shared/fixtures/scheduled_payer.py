"""An isolated billing account for scheduled worker comparisons."""

from contextlib import asynccontextmanager

from app.core.config import settings
from app.core.database import async_session_maker
from app.models.billing.billing import PersonalBillingAccount
from app.services.billing.payer import configure_current_personal_account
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
