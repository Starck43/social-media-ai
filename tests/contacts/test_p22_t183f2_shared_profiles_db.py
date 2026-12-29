"""Local PostgreSQL proof: explicit sharing, source preservation, scope and revocation."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.models import UnifiedMessage, WorkspaceConnection, WorkspaceConnectionSecret
from app.services.communications.history_intake import history_binding
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.contacts.manual_create import create_manual_contact
from app.services.contacts.shared_profiles import (
    ShareUnavailable,
    confirm_shared_profile,
    grant_shared_profile,
    preview_shared_profile,
    projected_shared_profiles,
    revoke_shared_profile,
)
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def settings_fixture(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", True)


async def test_explicit_share_does_not_move_original_and_revocation_hides_projection(personal_world):
    world = personal_world
    tenant = world.tenants[0].id
    owner = world.users[0]
    mailbox = "owner@example.invalid"
    peer = "peer@example.invalid"
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        target = await create_manual_contact(workspace_id=tenant, name="Chosen")
        async with async_session_maker.begin() as session:
            conn = WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=owner.id,
                platform="email",
                provider_id="mailru_mail",
                auth_method="app_password",
                schema_version=CATALOG_VERSION,
                label="Synthetic",
                account_key=mailbox,
                state="verified",
                is_active=True,
                config={
                    "account_login": mailbox,
                    "imap_folders": ["INBOX"],
                    "history_intake": {
                        "active": True,
                        "owner_user_id": owner.id,
                        "account_key": mailbox,
                        "grant_id": str(uuid4()),
                        "folders": ["INBOX"],
                    },
                    "imap_sync_state": {"INBOX": {"uidvalidity": 7, "last_uid": 9}},
                },
            )
            session.add(conn)
            await session.flush()
            session.add(WorkspaceConnectionSecret(connection_id=conn.id, secret_encrypted="synthetic-unused"))
            binding = history_binding(conn)
            conn.config = {**conn.config, "history_cursor": {"account": binding.account_pin, "binding": binding.digest}}
            result = await ingest(
                session,
                IngestMessageInput(
                    connection_id=conn.id,
                    channel="email",
                    original_id="INBOX:7:9",
                    direction="inbound",
                    sent_at=datetime.now(timezone.utc),
                    sender=peer,
                    recipient=mailbox,
                    participants=(peer, mailbox),
                    content_hash="sha256:" + "1" * 64,
                ),
            )
            mid, source, connection = result.message.id, result.contact_id, conn.id
            assert source != target
        async with async_session_maker.begin() as session:
            preview = await preview_shared_profile(session, message_id=mid, contact_id=target)
            grant = await grant_shared_profile(
                session, workspace_id=tenant, message_id=mid, contact_id=target, preview_snapshot=preview["snapshot"]
            )
            assert await projected_shared_profiles(session, target) == []
        async with async_session_maker.begin() as session:
            assert await confirm_shared_profile(session, workspace_id=tenant, grant_id=grant) == "applied"
            assert await confirm_shared_profile(session, workspace_id=tenant, grant_id=grant) == "already_applied"
            message = await session.get(UnifiedMessage, mid)
            assert (message.contact_id, message.connection_id) == (source, connection)
    with tenant_scope(tenant), permission_scope(world.users[1], member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            assert await projected_shared_profiles(session, target) == [
                {"kind": "email", "value": peer, "verified": False, "workspace_shared": True}
            ]
            with pytest.raises(ShareUnavailable):
                await revoke_shared_profile(session, workspace_id=tenant, grant_id=grant)
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            await revoke_shared_profile(session, workspace_id=tenant, grant_id=grant)
            assert await projected_shared_profiles(session, target) == []
