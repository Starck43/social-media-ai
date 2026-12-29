"""Socket-only disposable PostgreSQL: real P15 ingest, tenant identity, timeline, origin and revocation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.agent.toolset.communications import contact_timeline
from app.api.v1.endpoints.communication import get_communication_contact_messages
from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.models import Contact, ContactIdentity, WorkspaceConnection
from app.models.managers.contact_manager import ContactUnavailable
from app.services.communications.inbox import list_contact_messages
from app.services.communications.ingest import IngestMessageInput, ingest, ingest_telegram_update
from app.services.contacts.identity import identity_values
from app.services.contacts.manual_create import create_manual_contact
from app.services.planner.tasks import PlannerUnavailable
from app.services.workspace.task_surface import quick_origin

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _seed(workspace, monkeypatch):
    for key in ("PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, key, Fernet.generate_key().decode())
    tenant = workspace.tenants[0].id
    instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with async_session_maker() as session, session.begin():

        def account(mail, owner):
            return WorkspaceConnection(
                tenant_id=tenant,
                owner_user_id=owner,
                platform="email" if mail else "telegram",
                provider_id="mailru_mail" if mail else "telegram",
                auth_method="app_password" if mail else "bot_token",
                schema_version=CATALOG_VERSION,
                label="synthetic",
                account_key=f"{uuid4().hex}@example.invalid",
                config={},
                is_active=True,
                state="verified",
            )

        tg, mail, private = (
            account(False, workspace.user.id),
            account(True, workspace.user.id),
            account(True, workspace.other_user.id),
        )
        contact, namesake = (Contact(tenant_id=tenant, display_name_encrypted="Alex") for _ in range(2))
        session.add_all([tg, mail, private, contact, namesake])
        await session.flush()
        for person, source, kind, value in (
            (contact, tg, "telegram_id", "19"),
            (contact, mail, "email", "a@example.org"),
            (contact, private, "email", "a@example.org"),
            (namesake, mail, "email", "b@example.org"),
        ):
            session.add(
                ContactIdentity(
                    tenant_id=tenant,
                    contact_id=person.id,
                    connection_id=source.id,
                    kind=kind,
                    **identity_values(kind, value),
                )
            )
        await session.flush()

        async def letter(uid, seconds, *, address="a@example.org", source=mail):
            return await ingest(
                session,
                IngestMessageInput(
                    connection_id=source.id,
                    channel="email",
                    original_id=f"INBOX:3:{uid}",
                    direction="inbound",
                    sent_at=instant + timedelta(seconds=seconds),
                    sender=address,
                    recipient="team@example.org",
                    participants=(address, "team@example.org"),
                    subject=f"Private subject {uid}",
                    original_url="imap://example.invalid/inbox",
                ),
            )

        async def telegram(chat, mid, seconds):
            return await ingest_telegram_update(
                session,
                connection_id=tg.id,
                update={
                    "message": {
                        "chat": {"id": chat},
                        "message_id": mid,
                        "from": {"id": 19},
                        "date": int(instant.timestamp()) + seconds,
                        "text": "not a transcript",
                    }
                },
            )

        # ID order is not event order. Two events have exactly the same timestamp.
        newest = await letter(1, 30)
        oldest = await telegram(19, 1, 10)
        tied_a = await letter(2, 20)
        tied_b = await telegram(19, 2, 20)
        assert not (await telegram(19, 2, 20)).created
        assert (await telegram(-99, 3, 60)).contact_id == contact.id
        assert (await letter(3, 60, address="b@example.org")).contact_id == namesake.id
        assert (await letter(4, 60, source=private)).contact_id == contact.id
        hidden = await letter(5, 60)
        hidden.message.is_hidden = True
        oldest.message.unavailable_at = instant + timedelta(minutes=5)
        return SimpleNamespace(
            contact=contact.id,
            mail=mail.id,
            tg=tg.id,
            hidden=hidden.message.id,
            ids=[result.message.id for result in (oldest, tied_a, tied_b, newest)],
            thread=newest.thread.id,
        )


async def test_two_connectors_ties_groups_hidden_and_legacy_anchor(workspace, monkeypatch):
    with workspace.scope():
        fixture = await _seed(workspace, monkeypatch)
        page = await get_communication_contact_messages(
            contact_id=fixture.contact, channel=None, limit=2, before_id=None
        )
        assert page.coverage == "partial" and page.next_cursor
        assert [row.id for row in page.items] == fixture.ids[2:]
        assert {row.connection_id for row in page.items} == {fixture.mail, fixture.tg}
        assert all(row.original_url is None for row in page.items)
        async with async_session_maker() as session:
            for params in ({"cursor": page.next_cursor}, {"before_id": page.next_before_id}):
                older = await list_contact_messages(session, fixture.contact, limit=2, **params)
                assert [row["id"] for row in older["items"]] == fixture.ids[:2]
                assert older["items"][0]["is_unavailable"] and older["next_cursor"] is None
            with pytest.raises(ValueError):
                await list_contact_messages(session, fixture.contact, before_id=fixture.hidden)
            with pytest.raises(ValueError):
                await list_contact_messages(session, fixture.contact, cursor=page.next_cursor, channel="email")
        summary = await contact_timeline(fixture.contact)
        assert [row["id"] for row in summary["items"]] == fixture.ids
        assert summary["page_summary"] == {"inbound": 4, "outbound": 0}
        assert "@example.org" not in repr(summary) and "Private subject" not in repr(summary)


async def test_stale_origin_cursor_and_membership_are_not_authority(workspace, monkeypatch):
    with workspace.scope():
        fixture = await _seed(workspace, monkeypatch)
        origin = dict(origin="timeline", origin_id=fixture.ids[-1], thread_id=fixture.thread)
        assert (await quick_origin(**origin))["connection_id"] == fixture.mail
        page = await contact_timeline(fixture.contact, limit=1)
        assert page["next_cursor"]
        async with async_session_maker() as session, session.begin():
            account = await session.get(WorkspaceConnection, fixture.mail)
            account.is_active = False
        with pytest.raises(PlannerUnavailable):
            await quick_origin(**origin)
        for token in (None, page["next_cursor"]):
            result = await contact_timeline(fixture.contact, cursor=token)
            assert [row["id"] for row in result["items"]] == fixture.ids[::2]
    with workspace.scope(index=1):
        async with async_session_maker() as session:
            with pytest.raises(ContactUnavailable):
                await list_contact_messages(session, fixture.contact)
    with workspace.scope(grants=frozenset()):
        assert (await contact_timeline(fixture.contact))["code"] == "timeline_unavailable"


async def test_manual_identity_preserves_bound_history_and_origin(workspace, monkeypatch):
    with workspace.scope():
        fixture = await _seed(workspace, monkeypatch)
        tenant = workspace.tenants[0].id
        origin = dict(origin="timeline", origin_id=fixture.ids[-1], thread_id=fixture.thread)
        assert (await quick_origin(**origin))["connection_id"] == fixture.mail

        manual = await create_manual_contact(workspace_id=tenant, name="New contact", email="A@EXAMPLE.ORG")
        assert manual != fixture.contact
        async with async_session_maker() as session:
            assert (await list_contact_messages(session, manual))["items"] == []
            page = await list_contact_messages(session, fixture.contact)
            assert [row["id"] for row in page["items"]] == fixture.ids
        assert (await quick_origin(**origin))["connection_id"] == fixture.mail

        # A verified conflicting owner remains an ambiguity, even with an exact mailbox match.
        async with async_session_maker() as session, session.begin():
            identity = await session.scalar(
                select(ContactIdentity).where(ContactIdentity.tenant_id == tenant, ContactIdentity.contact_id == manual)
            )
            assert identity.connection_id is None and not identity.verified
            identity.verified = True
        async with async_session_maker() as session:
            page = await list_contact_messages(session, fixture.contact)
            assert [row["id"] for row in page["items"]] == fixture.ids[::2]
        with pytest.raises(PlannerUnavailable):
            await quick_origin(**origin)
