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
        private = [
            Contact(tenant_id=tenant, display_name_encrypted=f"Private {i}") for i in range(2)
        ]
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
