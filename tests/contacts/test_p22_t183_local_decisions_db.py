"""Standalone PostgreSQL contract: T183 is disabled pending F1 provenance."""

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.agent import runtime
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import ContactMergeDecision
from app.services.contacts import decisions
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_standalone_denial_and_advice_only_leave_zero_decisions(personal_world, monkeypatch):
    tenant = personal_world.tenants[0].id
    actor = personal_world.users[0]
    monkeypatch.setattr(settings, "CONTACT_LOCAL_MERGE_ENABLED", False)
    with tenant_scope(tenant), permission_scope(actor, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            query = select(func.count(ContactMergeDecision.id)).where(ContactMergeDecision.tenant_id == tenant)
            assert await session.scalar(query) == 0
            with pytest.raises(PermissionError):
                await decisions.propose_local_merge(session, 4, 5)
            with pytest.raises(PermissionError):
                await decisions.decide_local_merge(session, 3, approve=True)
            reply, _ = await runtime._dispatch_or_stage(
                SimpleNamespace(channel="web", state={}, chat_id=str(actor.id)),
                "propose_contact_merge",
                {"source_contact_id": 4, "target_contact_id": 5},
                "forced-call",
                SimpleNamespace(),
                advisory_only=True,
            )
            assert "advisory_write_blocked" in reply
            assert await session.scalar(query) == 0
