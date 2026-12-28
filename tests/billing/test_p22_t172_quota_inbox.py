"""Exercise the account-holder boundary from admission through the actual personal inbox."""

import asyncio
import os

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import LLMTokenAllowanceReservation, NotificationReceipt
from app.services.ai.plan_credits import notify_managed_usage
from app.services.ai.settlement import LLMSettlementService
from app.services.notifications.inbox import PersonalInbox
from tests.billing.test_p22_t164_owner_charges import accounts, actor, launch, reserve
from tests.support.schema_guard import require_isolated_schema


@pytest.mark.asyncio
@pytest.mark.tenancy
async def test_delegated_settlement_notifies_only_payer_and_deduplicates(monkeypatch):
    require_isolated_schema()
    if os.environ.get("P22_T164_DISPOSABLE") != "1":
        pytest.skip("Immutable ledger requires disposable PostgreSQL")
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    methods = ["wall.get", "groups.getById", "users.get", "newsfeed.search"]
    monkeypatch.setattr(settings, "VK_SERVICE_KEY", "synthetic")
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_GRANTS", methods)
    monkeypatch.setattr(settings, "VK_SERVICE_METHOD_SCOPES", {method: [] for method in methods})
    case, _ = await accounts(False)
    await launch(case, False)
    admission = await reserve(case)
    monkeypatch.setattr(settings, "USER_SERVICE_PLANS_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_DISPATCH_SEAM_ENABLED", True)
    with tenant_scope(case.tenant.id):
        async with async_session_maker() as db:
            cycle_id = await db.scalar(
                select(LLMTokenAllowanceReservation.cycle_id).filter_by(dispatch_id=admission.dispatch_id)
            )
        assert cycle_id
        # All 64 units are held, none spent.
        await notify_managed_usage(cycle_id)
        with actor(case.owner, case.tenant, "owner"):
            assert not await PersonalInbox(case.owner).entries()
        evidence = {
            "accounting_usage": {"prompt_tokens": 63, "completion_tokens": 1},
            "accounting_cost_reported": True,
            "accounting_cost_usd": "0.001",
        }
        await LLMSettlementService().settle(admission, outcome="succeeded", evidence=evidence)
        with actor(case.owner, case.tenant, "owner"):
            (entry,) = await PersonalInbox(case.owner).entries()
            assert entry.category == "limits"
            assert entry.event.related_entity_type == "managed_quota"
            assert "100%" in entry.event.title
            assert "account-tariff" in entry.destination
        await asyncio.gather(notify_managed_usage(cycle_id), notify_managed_usage(cycle_id))
        with actor(case.owner, case.tenant, "owner"):
            (same,) = await PersonalInbox(case.owner).entries()
            assert entry.event.id == same.event.id
        async with async_session_maker() as db:
            assert list(
                await db.scalars(select(NotificationReceipt.user_id).filter_by(notification_id=entry.event.id))
            ) == [case.owner.id]
        with actor(case.maria, case.tenant, case.role):
            assert not await PersonalInbox(case.maria).entries()
