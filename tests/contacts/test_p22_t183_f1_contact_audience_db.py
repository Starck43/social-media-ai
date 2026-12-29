"""Private aggregate names and connector-bound identities cannot become workspace-visible."""

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.models import Contact, ContactIdentity, WorkspaceConnection
from app.models.managers.contact_manager import ContactUnavailable
from app.services.contacts.identity import identity_values
from app.services.contacts.manual_create import create_manual_contact
from app.services.contacts.workspace import ContactPrivacy, contact_detail, list_contacts
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_legacy_profiles_do_not_become_public_when_connection_disappears(personal_world, monkeypatch):
    monkeypatch.setattr(settings, "CONTACT_LOCAL_MERGE_ENABLED", True)
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    world = personal_world
    tenant = world.tenants[0].id
    async with async_session_maker() as session, session.begin():
        connections = [
            WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=user.id,
                platform="email",
                provider_id="mailru_mail",
                auth_method="app_password",
                schema_version=CATALOG_VERSION,
                label="Synthetic",
                account_key=f"{uuid4().hex}@example.invalid",
                config={},
                is_active=True,
                state="verified",
            )
            for user in world.users[:2]
        ]
        private = [Contact(tenant_id=tenant, display_name_encrypted=f"Private {i}") for i in range(2)]
        session.add_all(connections + private)
        await session.flush()
        ids = [row.id for row in private]
        connection_ids = [row.id for row in connections]
        session.add_all(
            [
                ContactIdentity(
                    tenant_id=tenant,
                    contact_id=row.id,
                    connection_id=connection.id,
                    kind="email",
                    **identity_values("email", "same@example.invalid"),
                )
                for row, connection in zip(private, connections)
            ]
        )

    with tenant_scope(tenant), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        manual = await create_manual_contact(workspace_id=tenant, name="Explicit manual")
        assert (await contact_detail(manual))["display_name"] == "Explicit manual"
    for user in world.users[:2]:
        with tenant_scope(tenant), permission_scope(user, member_grants=workspace_grants("owner")):
            assert {row["id"] for row in (await list_contacts())["items"]} == {manual}
            for cid in ids:
                with pytest.raises(ContactUnavailable):
                    await contact_detail(cid)
                with pytest.raises(ContactUnavailable):
                    await ContactPrivacy.export_contact(cid)

    async with async_session_maker() as session, session.begin():
        for connection_id in connection_ids:
            row = await session.get(WorkspaceConnection, connection_id)
            await session.delete(row)
    with tenant_scope(tenant), permission_scope(world.users[1], member_grants=workspace_grants("owner")):
        assert {row["id"] for row in (await list_contacts())["items"]} == {manual}
        for cid in ids:
            with pytest.raises(ContactUnavailable):
                await contact_detail(cid)


async def test_bitrix_disconnect_or_missing_link_never_promotes_import(personal_world, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import delete, select

    from app.models import ContactMergeDecision
    from app.models.crm.entity import CrmEntity
    from app.services.contacts.decisions import ContactDecisionUnavailable, decide_local_merge, propose_local_merge
    from app.services.crm.sync import BitrixSyncService

    monkeypatch.setattr(settings, "CONTACT_LOCAL_MERGE_ENABLED", True)
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    world = personal_world
    tenant = world.tenants[0].id
    with tenant_scope(tenant), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        manual = await create_manual_contact(workspace_id=tenant, name="Manual", email="same@example.invalid")
        async with async_session_maker.begin() as session:
            connection = WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=world.users[0].id,
                platform="bitrix24",
                provider_id="bitrix24",
                auth_method="oauth2",
                schema_version=CATALOG_VERSION,
                label="Synthetic CRM",
                account_key=f"{uuid4().hex}.bitrix24.invalid",
                config={},
                is_active=True,
                state="verified",
            )
            session.add(connection)
            await session.flush()
            connection_id = connection.id
            entity = await BitrixSyncService()._upsert_entity_record(
                session,
                tenant_id=tenant,
                connection=connection,
                entity_kind="contact",
                record={"ID": "777", "NAME": "Imported", "EMAIL": [{"VALUE": "same@example.invalid"}]},
                synced_at=datetime.now(timezone.utc),
            )
            imported = entity.contact_id
            entity_id = entity.id
            assert imported != manual
            assert (await session.get(Contact, imported)).workspace_shared is False
            # Stand-in for a pre-fix persisted review: the imported side can never be approved.
            review = ContactMergeDecision(
                tenant_id=tenant,
                actor_id=world.users[0].id,
                source_contact_id=imported,
                target_contact_id=manual,
                snapshot="0" * 64,
                state="pending",
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            session.add(review)
            await session.flush()
            review_id = review.id
        assert (await contact_detail(manual))["display_name"] == "Manual"
        await Contact.objects.attach_identity(manual, "phone", "+79991111111", verified=True)
        assert {item["id"] for item in (await list_contacts())["items"]} == {manual}
        async with async_session_maker.begin() as session:
            # Historical bad association must not turn manual fields into imported fields.
            entity = await session.get(CrmEntity, entity_id)
            entity.contact_id = manual
            await session.flush()
            connection = await session.get(WorkspaceConnection, connection_id)
            refreshed = await BitrixSyncService()._upsert_entity_record(
                session,
                tenant_id=tenant,
                connection=connection,
                entity_kind="contact",
                record={"ID": "777", "NAME": "Provider rename", "COMMENTS": "Provider notes"},
                synced_at=datetime.now(timezone.utc),
            )
            raw_manual = await session.get(Contact, manual)
            assert refreshed.contact_id == manual  # old link not silently moved
            assert raw_manual.display_name_encrypted == "Manual" and raw_manual.notes_encrypted is None
        with pytest.raises(ContactUnavailable):
            await contact_detail(manual)
        async with async_session_maker.begin() as session:
            # Generic OAuth disconnect changes these metadata without promoting contacts.
            connection = await session.get(WorkspaceConnection, connection_id)
            connection.is_active = False
            connection.state = "disabled"
        with pytest.raises(ContactUnavailable):
            await contact_detail(imported)
        async with async_session_maker.begin() as session:
            # Simulate detachment of previously synchronized CRM entity and identity rows.
            entity = await session.get(CrmEntity, entity_id)
            entity.contact_id = None
            await session.execute(delete(ContactIdentity).where(ContactIdentity.contact_id == imported))
        assert {item["id"] for item in (await list_contacts())["items"]} == {manual}
        async with async_session_maker.begin() as session:
            with pytest.raises(ContactDecisionUnavailable):
                await propose_local_merge(session, imported, manual)
            assert await decide_local_merge(session, review_id, approve=True) == "stale"
        # A manually created row cannot be bound to a connector via the generic writer.
        with pytest.raises(ContactUnavailable):
            await Contact.objects.attach_identity(manual, "email", "other@example.invalid", connection_id=connection_id)
        async with async_session_maker.begin() as session:
            # Even a later hard connection deletion does not turn the orphan into a manual row.
            await session.delete(await session.get(WorkspaceConnection, connection_id))
            assert await session.scalar(select(Contact.workspace_shared).where(Contact.id == imported)) is False
        assert {item["id"] for item in (await list_contacts())["items"]} == {manual}
        assert (await contact_detail(manual))["display_name"] == "Manual"
