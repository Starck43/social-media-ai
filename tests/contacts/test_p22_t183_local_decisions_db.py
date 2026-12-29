"""Local-only PostgreSQL verification of lock, scope and durable decision semantics."""

import asyncio
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, func, select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.models import Contact, ContactIdentity, ContactMergeJournal, WorkspaceConnection
from app.models.crm.entity import CrmEntity
from app.services.contacts.decisions import (
    ContactDecisionUnavailable,
    decide_local_merge,
    list_local_merge_decisions,
    propose_local_merge,
)
from app.services.contacts.manual_create import create_manual_contact
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def pii_keys(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    # Run this suite only on the integrated F1 marker migration and explicit gate.
    monkeypatch.setattr(settings, "CONTACT_LOCAL_MERGE_ENABLED", True)


async def _call(world, function, *args, actor=0, space=0, **kwargs):
    with (
        tenant_scope(world.tenants[space].id),
        permission_scope(world.users[actor], member_grants=workspace_grants("owner")),
    ):
        async with async_session_maker.begin() as session:
            return await function(session, *args, **kwargs)


async def _pair(world):
    tenant = world.tenants[0].id
    with tenant_scope(tenant), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        first = await create_manual_contact(workspace_id=tenant, name="Same name", email="source@example.invalid")
        second = await create_manual_contact(workspace_id=tenant, name="Same name", email="survivor@example.invalid")
    return first, second


async def test_merge_decision_is_private_and_approval_is_exactly_once(personal_world):
    world = personal_world
    source, target = await _pair(world)
    review, repeated = await asyncio.gather(
        _call(world, propose_local_merge, source, target),
        _call(world, propose_local_merge, source, target),
    )
    assert review == repeated
    projected = await _call(world, list_local_merge_decisions)
    assert [row["id"] for row in projected] == [review]
    assert projected[0]["source"]["name"] == projected[0]["target"]["name"] == "Same name"
    assert (projected[0]["source"]["id"], projected[0]["target"]["id"]) == (source, target)
    assert await _call(world, list_local_merge_decisions, actor=1) == []
    with pytest.raises(ContactDecisionUnavailable):
        await _call(world, decide_local_merge, review, approve=True, actor=1)
    assert await asyncio.gather(
        _call(world, decide_local_merge, review, approve=True),
        _call(world, decide_local_merge, review, approve=True),
    ) == ["approved", "approved"]
    assert await _call(world, list_local_merge_decisions) == []
    async with async_session_maker() as session:
        assert await session.scalar(select(Contact.merged_into_id).where(Contact.id == source)) == target
        assert (
            await session.scalar(
                select(func.count(ContactMergeJournal.id)).where(ContactMergeJournal.source_contact_id == source)
            )
            == 1
        )


async def test_edit_between_proposal_and_approval_prevents_write(personal_world):
    world = personal_world
    source, target = await _pair(world)
    review = await _call(world, propose_local_merge, source, target)
    with tenant_scope(world.tenants[0].id), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        await Contact.objects.update_by_id(source, standing="important")
    assert await _call(world, decide_local_merge, review, approve=True) == "stale"
    async with async_session_maker() as session:
        assert await session.scalar(select(Contact.merged_into_id).where(Contact.id == source)) is None


async def test_disconnected_crm_contact_remains_unproven_and_cannot_be_merged(personal_world):
    from app.services.contacts.identity import identity_values

    world = personal_world
    tenant = world.tenants[0].id
    _, target = await _pair(world)
    owner = world.users[0]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            conn = WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=owner.id,
                platform="crm",
                provider_id="bitrix24",
                auth_method="oauth",
                schema_version=CATALOG_VERSION,
                label="Synthetic CRM",
                account_key="crm.example.invalid",
                config={},
                is_active=True,
                state="verified",
            )
            imported = Contact(tenant_id=tenant, display_name_encrypted="Same name")
            session.add_all([conn, imported])
            await session.flush()
            source, connection = imported.id, conn.id
            session.add_all(
                [
                    CrmEntity(
                        tenant_id=tenant,
                        connection_id=connection,
                        contact_id=source,
                        provider="bitrix24",
                        entity_kind="contact",
                        external_id="99",
                        title_encrypted="Same name",
                        last_synced_at=datetime.now(timezone.utc),
                    ),
                    ContactIdentity(
                        tenant_id=tenant,
                        contact_id=source,
                        connection_id=connection,
                        kind="bitrix24_contact",
                        **identity_values("bitrix24_contact", "99"),
                    ),
                ]
            )
        # Stronger than soft disconnect: simulate removal of both provenance relationships.
        async with async_session_maker.begin() as session:
            await session.execute(delete(WorkspaceConnection).where(WorkspaceConnection.id == connection))
        async with async_session_maker.begin() as session:
            row = await session.get(Contact, source)
            assert row is not None and row.workspace_shared is False
            assert (
                await session.scalar(select(func.count(ContactIdentity.id)).where(ContactIdentity.contact_id == source))
                == 0
            )
            assert await session.scalar(select(func.count(CrmEntity.id)).where(CrmEntity.contact_id == source)) == 0
            with pytest.raises(ContactDecisionUnavailable):
                await propose_local_merge(session, source, target)
            assert row.merged_into_id is None
