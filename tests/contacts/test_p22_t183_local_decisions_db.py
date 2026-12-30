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


async def test_inverse_refuses_existing_decision(personal_world, monkeypatch):
    import runpy
    from datetime import datetime, timezone
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from cryptography.fernet import Fernet

    from app.models import Contact

    path = Path(__file__).resolve().parents[2] / "migrations/current/0012_p22t183_contact_decisions.py"
    inverse = runpy.run_path(str(path))["downgrade"]

    def downgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            inverse()

    for key in ("PII_ENCRYPTION_KEYS", "PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, key, Fernet.generate_key().decode())
    tenant = personal_world.tenants[0].id
    actor = personal_world.users[0]
    with tenant_scope(tenant), permission_scope(actor, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            first, second = (Contact(tenant_id=tenant, display_name_encrypted=name) for name in ("Alex", "Sam"))
            session.add_all([first, second])
            await session.flush()
            decision = ContactMergeDecision(
                tenant_id=tenant,
                actor_id=actor.id,
                source_contact_id=first.id,
                target_contact_id=second.id,
                snapshot="a" * 64,
                state="pending",
                expires_at=datetime.now(timezone.utc),
            )
            session.add(decision)
            await session.flush()
            with pytest.raises(RuntimeError, match="contact_decisions_inverse_refused"):
                await (await session.connection()).run_sync(downgrade)
            await session.refresh(decision)
            assert decision.state == "pending"
            await session.rollback()
