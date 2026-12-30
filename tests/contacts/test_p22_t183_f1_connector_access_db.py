"""A workspace role does not grant access to another member's private connectors."""

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.bitrix24.client import Bitrix24Error
from app.integrations.catalog import CATALOG_VERSION
from app.models import Contact, ContactIdentity, MessageThread, UnifiedMessage, WorkspaceConnection
from app.models.crm.entity import CrmEntity
from app.services.communications.inbox import (
    InboxItemUnavailable,
    archive_thread,
    hide_message_locally,
    mark_thread_read,
)
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.contacts.identity import identity_index, identity_values
from app.services.contacts.manual_create import create_manual_contact
from app.services.crm.cards import crm_contact_card_service
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def pii_keys(monkeypatch):
    for key in ("PII_ENCRYPTION_KEYS", "PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, key, Fernet.generate_key().decode())


def _account(tenant, user, *, mail=False):
    return WorkspaceConnection(
        tenant_id=tenant,
        owner_user_id=user.id,
        platform="email" if mail else "bitrix24",
        provider_id="mailru_mail" if mail else "bitrix24",
        auth_method="app_password" if mail else "oauth2",
        schema_version=CATALOG_VERSION,
        label="Synthetic",
        account_key=f"{uuid4().hex}.example.invalid",
        config={},
        is_active=True,
        state="verified",
    )


async def test_bitrix_cards_and_matches_require_live_owned_connection(personal_world):
    tenant = personal_world.tenants[0].id
    actor, other = personal_world.users[:2]
    service = crm_contact_card_service
    now = datetime.now(timezone.utc)
    with tenant_scope(tenant), permission_scope(actor, member_grants=workspace_grants("owner")):
        # An identity from another connector must not become matching evidence.
        await create_manual_contact(workspace_id=tenant, name="Manual", email="secret@example.invalid")
        async with async_session_maker.begin() as session:
            own, foreign = _account(tenant, actor), _account(tenant, other)
            contacts = [Contact(tenant_id=tenant, display_name_encrypted=name) for name in ("A", "B")]
            session.add_all([own, foreign, *contacts])
            await session.flush()
            shared = identity_index("email", "same@example.invalid")
            cards = [
                CrmEntity(
                    tenant_id=tenant,
                    connection_id=account.id,
                    entity_kind="contact",
                    external_id="1",
                    contact_id=person.id,
                    title_encrypted=title,
                    last_synced_at=now,
                    personal_fields_encrypted=json.dumps({"birthday": date, "email_blind_indexes": [shared]}),
                )
                for account, person, title, date in (
                    (own, contacts[0], "My card", "1991-02-03"),
                    (foreign, contacts[1], "Private card", "1980-04-05"),
                )
            ]
            session.add_all(cards)
            session.add(
                ContactIdentity(
                    tenant_id=tenant,
                    contact_id=contacts[0].id,
                    connection_id=foreign.id,
                    kind="email",
                    **identity_values("email", "secret@example.invalid"),
                )
            )
            session.add(
                CrmEntity(
                    tenant_id=tenant,
                    connection_id=foreign.id,
                    entity_kind="deal",
                    external_id="2",
                    contact_id=contacts[0].id,
                    title_encrypted="Private deal",
                    last_synced_at=now,
                )
            )
            await session.flush()
            first, second = (card.id for card in cards)
            own_id, other_id = own.id, foreign.id

        scope = {"tenant_id": tenant, "actor_id": actor.id}
        listing = await service.list_crm_contacts(**scope)
        assert [item["id"] for item in listing["items"]] == [first]
        assert listing["items"][0]["birthday"] == "1991-02-03"
        assert await service.list_crm_contacts(**scope, connection_id=other_id) == {"items": [], "total": 0}
        detail = await service.get_crm_contact_card(**scope, crm_entity_id=first)
        assert detail["title"] == "My card"
        assert detail["duplicate_candidates"] == [] and detail["identities"] == []
        assert detail["deals_summary"]["total_count"] == 0
        with pytest.raises(Bitrix24Error) as denied:
            await service.get_crm_contact_card(**scope, crm_entity_id=second)
        assert denied.value.status_code == 404 and denied.value.code == "crm_entity_not_found"
        with pytest.raises(Bitrix24Error) as spoofed:
            await service.list_crm_contacts(tenant_id=tenant, actor_id=other.id)
        assert spoofed.value.status_code == 403
        async with async_session_maker.begin() as session:
            account = await session.get(WorkspaceConnection, own_id)
            account.state = "disabled"
        assert await service.list_crm_contacts(**scope) == {"items": [], "total": 0}
        with pytest.raises(Bitrix24Error) as revoked:
            await service.get_crm_contact_card(**scope, crm_entity_id=first)
        assert revoked.value.code == "crm_entity_not_found"
    with tenant_scope(tenant), permission_scope(other, member_grants=workspace_grants("owner")):
        card = await service.get_crm_contact_card(tenant_id=tenant, actor_id=other.id, crm_entity_id=second)
        assert card["title"] == "Private card" and card["birthday"] == "1980-04-05"
        assert not card["duplicate_candidates"]
        # A deal on our portal may still carry an old link to another member's aggregate.
        scope = {"tenant_id": tenant, "actor_id": other.id}
        listing = await service.list_crm_contacts(**scope)
        deal = next(item for item in listing["items"] if item["entity_kind"] == "deal")
        assert deal["contact_id"] is None
        assert (await service.get_crm_contact_card(**scope, crm_entity_id=deal["id"]))["contact_id"] is None
        async with async_session_maker.begin() as session:
            linked = await session.get(CrmEntity, deal["id"])
            linked.personal_fields_encrypted = json.dumps({"email_blind_indexes": [shared]})
        card = await service.get_crm_contact_card(**scope, crm_entity_id=second)
        assert [match["candidate_crm_entity_id"] for match in card["duplicate_candidates"]] == [deal["id"]]
        assert card["duplicate_candidates"][0]["candidate_contact_id"] is None


@pytest.mark.parametrize("mutate", [mark_thread_read, archive_thread, hide_message_locally])
async def test_private_inbox_mutations_require_live_owner(personal_world, mutate):
    tenant = personal_world.tenants[0].id
    owner, other = personal_world.users[:2]
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            account = _account(tenant, owner, mail=True)
            session.add(account)
            await session.flush()
            result = await ingest(
                session,
                IngestMessageInput(
                    connection_id=account.id,
                    channel="email",
                    original_id="INBOX:5:21",
                    direction="inbound",
                    sent_at=datetime.now(timezone.utc),
                    sender="private@example.invalid",
                    recipient="owner@example.invalid",
                ),
            )
            cid, tid, mid = account.id, result.thread.id, result.message.id
    kwargs = {"message_id": mid} if mutate is hide_message_locally else {"thread_id": tid}
    with tenant_scope(tenant), permission_scope(other, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            with pytest.raises(InboxItemUnavailable):
                await mutate(session, **kwargs)
    with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker.begin() as session:
            thread = await session.get(MessageThread, tid)
            msg = await session.get(UnifiedMessage, mid)
            assert thread.message_count == thread.unread_count == 1
            assert not (thread.is_archived or msg.is_read or msg.is_archived or msg.is_hidden)
            assert await mutate(session, **kwargs)
            account = await session.get(WorkspaceConnection, cid)
            account.is_active = False
        async with async_session_maker.begin() as session:
            with pytest.raises(InboxItemUnavailable):
                await mutate(session, **kwargs)


async def test_greeting_status_does_not_expose_private_or_merged_contact(personal_world):
    from app.models.crm.greeting_history import GreetingHistory
    from app.services.crm.messaging import crm_messaging_service

    tenant = personal_world.tenants[0].id
    actor, other = personal_world.users[:2]
    today = datetime.now(timezone.utc).date()
    with tenant_scope(tenant), permission_scope(actor, member_grants=workspace_grants("owner")):
        shared = await create_manual_contact(workspace_id=tenant, name="Visible")
        async with async_session_maker.begin() as session:
            private = Contact(tenant_id=tenant, display_name_encrypted="Unproven")
            merged = Contact(
                tenant_id=tenant, display_name_encrypted="Merged", workspace_shared=True, merged_into_id=shared
            )
            session.add_all([private, merged])
            await session.flush()
            rows = [
                GreetingHistory(
                    tenant_id=tenant,
                    contact_id=cid,
                    event_type="birthday",
                    event_date=today,
                    year=today.year,
                    draft_text_encrypted="Synthetic",
                )
                for cid in (shared, private.id, merged.id)
            ]
            session.add_all(rows)
            await session.flush()
            visible, hidden, retired = (row.id for row in rows)
    with tenant_scope(tenant), permission_scope(other, member_grants=workspace_grants("owner")):
        status = crm_messaging_service.get_greeting_delivery_status
        for gid in (hidden, retired):
            with pytest.raises(Bitrix24Error) as denied:
                await status(tenant_id=tenant, actor_id=other.id, greeting_id=gid)
            assert denied.value.code == "greeting_not_found" and denied.value.status_code == 404
        assert (await status(tenant_id=tenant, actor_id=other.id, greeting_id=visible))["contact_id"] == shared
        with pytest.raises(Bitrix24Error) as spoofed:
            await status(tenant_id=tenant, actor_id=actor.id, greeting_id=visible)
        assert spoofed.value.status_code == 403


async def test_shared_greeting_recipient_does_not_share_sender_delivery(personal_world):
    from app.models.actions.business_command import BusinessCommand
    from app.models.communications.outbox import OutboxMessage, OutboxTarget
    from app.models.crm.greeting_history import GreetingHistory
    from app.services.communications.outbox_store import CAPABILITIES
    from app.services.crm.messaging import crm_messaging_service

    tenant = personal_world.tenants[0].id
    sender, other = personal_world.users[:2]
    now = datetime.now(timezone.utc)
    digest = "sha256:" + "1" * 64
    with tenant_scope(tenant), permission_scope(sender, member_grants=workspace_grants("owner")):
        recipient = await create_manual_contact(workspace_id=tenant, name="Shared recipient")

    # Keep the outbox and command graph in one rollback-only transaction.
    async with async_session_maker() as session:
        account = _account(tenant, sender, mail=True)
        message = OutboxMessage(
            tenant_id=tenant,
            author_id=sender.id,
            contact_id=recipient,
            idempotency_key=uuid4().hex,
            request_hash=digest,
            content_encrypted="Synthetic",
            content_hash=digest,
            purpose="greeting",
            state="sent",
            timezone="UTC",
            approved_by=sender.id,
            approved_hash=digest,
            approval_expires_at=now,
            scheduled_at=now,
        )
        session.add_all([account, message])
        await session.flush()
        command = BusinessCommand(
            tenant_id=tenant,
            capability=CAPABILITIES["email"],
            actor_user_id=sender.id,
            connection_id=account.id,
            idempotency_key=uuid4().hex,
            payload_hash=digest,
            state="succeeded",
        )
        session.add(command)
        await session.flush()
        target = OutboxTarget(
            tenant_id=tenant,
            message_id=message.id,
            channel="email",
            connection_id=account.id,
            identity_id=1,
            recipient_encrypted="recipient@example.invalid",
            credential_hash=digest,
            content_hash=digest,
            command_id=command.id,
            idempotency_key=uuid4().hex,
            state="sent",
            attempts=1,
            claim_token=str(uuid4()),
            claimed_at=now,
            provider_message_id="synthetic-private-message",
        )
        history = GreetingHistory(
            tenant_id=tenant,
            contact_id=recipient,
            event_type="birthday",
            event_date=now.date(),
            year=now.year,
            channel="email",
            draft_text_encrypted="Synthetic",
            status="approved",
            command_id=command.id,
        )
        session.add_all([target, history])
        await session.flush()
        scope = {"tenant_id": tenant, "greeting_id": history.id, "session": session}
        status = crm_messaging_service.get_greeting_delivery_status
        with tenant_scope(tenant), permission_scope(other, member_grants=workspace_grants("owner")):
            with pytest.raises(Bitrix24Error) as denied:
                await status(actor_id=other.id, **scope)
            assert denied.value.code == "greeting_not_found" and denied.value.status_code == 404
            assert history.status == "approved" and history.sent_at is None
            with pytest.raises(Bitrix24Error) as denied:
                await crm_messaging_service.send_greeting(actor_id=other.id, connection_id=account.id, **scope)
            assert denied.value.code == "greeting_not_found"
        with tenant_scope(tenant), permission_scope(sender, member_grants=workspace_grants("owner")):
            result = await status(actor_id=sender.id, **scope)
            assert result["provider_message_id"] == target.provider_message_id
            assert result["outbox_message_id"] == message.id and result["outbox_target_id"] == target.id
            assert result["status"] == "sent"
            with pytest.raises(Bitrix24Error) as duplicate:
                await crm_messaging_service.send_greeting(actor_id=sender.id, connection_id=account.id, **scope)
            assert duplicate.value.code == "greeting_already_processed" and duplicate.value.status_code == 409
            account.is_active = False
            await session.flush()
            with pytest.raises(Bitrix24Error) as revoked:
                await status(actor_id=sender.id, **scope)
            assert revoked.value.code == "greeting_not_found"
            account.is_active = True
            message.author_id = other.id
            await session.flush()
            with pytest.raises(Bitrix24Error) as changed:
                await status(actor_id=sender.id, **scope)
            assert changed.value.code == "greeting_not_found"


async def test_hidden_processed_greeting_send_is_indistinguishable_from_missing(personal_world):
    from app.models.crm.greeting_history import GreetingHistory
    from app.services.crm.messaging import crm_messaging_service

    tenant = personal_world.tenants[0].id
    actor = personal_world.users[1]
    today = datetime.now(timezone.utc).date()
    with tenant_scope(tenant), permission_scope(actor, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            private = Contact(tenant_id=tenant, display_name_encrypted="Private")
            session.add(private)
            await session.flush()
            history = GreetingHistory(
                tenant_id=tenant,
                contact_id=private.id,
                event_type="birthday",
                event_date=today,
                year=today.year,
                status="sent",
                draft_text_encrypted="Synthetic",
            )
            session.add(history)
            await session.flush()
            for lookup in ({"greeting_id": history.id}, {"contact_id": private.id, "year": today.year}):
                with pytest.raises(Bitrix24Error) as denied:
                    await crm_messaging_service.send_greeting(
                        tenant_id=tenant, actor_id=actor.id, connection_id=1, session=session, **lookup
                    )
                assert denied.value.code == "greeting_not_found" and denied.value.status_code == 404
