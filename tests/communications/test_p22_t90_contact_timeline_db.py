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
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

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


async def test_personal_directory_separate_owners_same_address_and_revocation(personal_world, monkeypatch):
    from app.core.access_catalog import workspace_grants
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.services.communications.contact_timeline import personal_contact_page
    from app.services.communications.inbox import get_thread_detail
    from app.services.communications.triage import list_triaged_threads
    from app.services.contacts.workspace import list_contacts
    from app.services.workspace.today import TodayRepository

    world = personal_world
    tenant = world.tenants[0].id
    for key in ("PII_ENCRYPTION_KEYS", "PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, key, Fernet.generate_key().decode())
    now = datetime.now(timezone.utc)
    references = []
    for owner in world.users[:2]:
        with tenant_scope(tenant), permission_scope(owner, member_grants=workspace_grants("owner")):
            async with async_session_maker.begin() as session:
                account = WorkspaceConnection(
                    tenant_id=tenant,
                    owner_user_id=owner.id,
                    platform="email",
                    provider_id="mailru_mail",
                    auth_method="app_password",
                    schema_version=CATALOG_VERSION,
                    label=f"Account {owner.id}",
                    account_key=f"{uuid4().hex}@example.invalid",
                    config={},
                    is_active=True,
                    state="verified",
                )
                session.add(account)
                await session.flush()
                for index, address in enumerate(("same@example.invalid", "extra@example.invalid")):
                    inserted = await ingest(
                        session,
                        IngestMessageInput(
                            connection_id=account.id,
                            channel="email",
                            original_id=f"INBOX:3:{index + 1}",
                            direction="inbound",
                            sent_at=now,
                            sender=address,
                            recipient=account.account_key,
                            participants=(address, account.account_key),
                            subject=f"Own subject {owner.id}",
                            # Equal subjects without an RFC root are grouped by the inbox.
                            external_message_id=f"<direct-{owner.id}-{index}@example.invalid>",
                        ),
                    )
                    references.append((owner.id, inserted.contact_id, account.id, inserted.thread.id))
    owner_a, owner_b = world.users[:2]
    assert len({ref[3] for ref in references}) == 4
    assert references[0][1] != references[2][1]
    with tenant_scope(tenant), permission_scope(owner_a, member_grants=workspace_grants("owner")):
        assert (await list_contacts())["items"] == []
        async with async_session_maker() as session:
            first = await personal_contact_page(session, limit=1)
            assert first["next_cursor"]
            older = await personal_contact_page(session, limit=1, cursor=first["next_cursor"])
            assert {first["items"][0]["id"], older["items"][0]["id"]} == {x[1] for x in references[:2]}
            assert all(item["account_label"] == f"Account {owner_a.id}" for item in first["items"] + older["items"])
            same_a = await list_contact_messages(session, references[0][1])
            assert {row["connection_id"] for row in same_a["items"]} == {references[0][2]}
            assert (await get_thread_detail(session, references[0][3]))["thread"]["id"] == references[0][3]
            triage = await list_triaged_threads(session)
            assert {row["thread_id"] for row in triage["items"]} == {x[3] for x in references[:2]}
            assert f"Own subject {owner_b.id}" not in repr(triage)
        unread = await TodayRepository().unread_threads(tenant, user_id=owner_a.id)
        assert {th.id for th in unread} == {x[3] for x in references[:2]}
        async with async_session_maker() as session:
            with pytest.raises(ContactUnavailable):
                await list_contact_messages(session, references[2][1])
    with tenant_scope(tenant), permission_scope(owner_b, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            own = await personal_contact_page(session)
            assert {item["id"] for item in own["items"]} == {x[1] for x in references[2:]}
            assert owner_a.id != owner_b.id
            assert all(item["account_label"] == f"Account {owner_b.id}" for item in own["items"])
            with pytest.raises(ValueError):
                await personal_contact_page(session, cursor=first["next_cursor"])
        async with async_session_maker.begin() as session:
            account = await session.get(WorkspaceConnection, references[2][2])
            account.is_active = False
            account.state = "disabled"
        async with async_session_maker() as session:
            assert (await personal_contact_page(session))["items"] == []
            assert (await list_triaged_threads(session))["items"] == []
            with pytest.raises(ContactUnavailable):
                await list_contact_messages(session, references[2][1])
    with tenant_scope(tenant), permission_scope(owner_a, member_grants=workspace_grants("owner")):
        async with async_session_maker() as session:
            assert {item["id"] for item in (await personal_contact_page(session))["items"]} == {
                x[1] for x in references[:2]
            }
        # Without a root, equal subjects can group different correspondents.
        # Neither peer of such a thread is evidence for a personal history.
        async with async_session_maker.begin() as session:
            account = await session.get(WorkspaceConnection, references[0][2])
            group = []
            for uid in (3, 4):
                result = await ingest(
                    session,
                    IngestMessageInput(
                        connection_id=account.id,
                        channel="email",
                        original_id=f"INBOX:3:{uid}",
                        direction="inbound",
                        sent_at=now,
                        sender=f"group-{uid}@example.invalid",
                        recipient=account.account_key,
                        subject="Shared subject without a root",
                    ),
                )
                group.append((result.thread.id, result.contact_id))
            assert group[0][0] == group[1][0]
            assert group[0][1] != group[1][1]
        async with async_session_maker() as session:
            assert {item["id"] for item in (await personal_contact_page(session))["items"]} == {
                x[1] for x in references[:2]
            }
            for _, cid in group:
                with pytest.raises(ContactUnavailable):
                    await list_contact_messages(session, cid)


async def test_personal_directory_distinguishes_manual_and_unproven_unbound_identity(workspace, monkeypatch):
    from app.services.communications.contact_timeline import personal_contact_page
    from app.services.contacts.manual_create import create_manual_contact

    with workspace.scope():
        await _seed(workspace, monkeypatch)
        tenant = workspace.tenants[0].id

        async def directory():
            async with async_session_maker() as session:
                return (await personal_contact_page(session))["items"]

        before = await directory()
        private = next(item["id"] for item in before if item["display_name"] == "b@example.org")
        manual = await create_manual_contact(workspace_id=tenant, name="Manual B", email="b@example.org")
        assert private != manual
        assert await directory() == before

        # A legacy aggregate without positive provenance must retain the ambiguity veto.
        async with async_session_maker.begin() as session:
            row = await session.get(Contact, manual)
            row.workspace_shared = False
        assert await directory() == [item for item in before if item["id"] != private]
        async with async_session_maker() as session:
            with pytest.raises(ContactUnavailable):
                await list_contact_messages(session, private)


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


async def test_personal_directory_and_timeline_resume_after_group_mail(workspace, monkeypatch):
    from app.services.communications.contact_timeline import personal_contact_page

    with workspace.scope():
        fixture = await _seed(workspace, monkeypatch)
        async with async_session_maker.begin() as session:
            directory = await personal_contact_page(session)
            peer = next(item for item in directory["items"] if item["display_name"] == "b@example.org")
            original = await list_contact_messages(session, peer["id"])
            assert len(original["items"]) == 1
            for uid in range(100, 201):
                group = await ingest(
                    session,
                    IngestMessageInput(
                        connection_id=fixture.mail,
                        channel="email",
                        original_id=f"INBOX:3:{uid}",
                        direction="inbound",
                        sent_at=datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(seconds=uid),
                        sender="b@example.org",
                        recipient="team@example.org",
                        participants=("b@example.org", "team@example.org", "other@example.org"),
                        subject="Group conversation",
                    ),
                )
                assert group.created and group.contact_id == peer["id"] and group.thread.contact_id == peer["id"]
            group_thread_id = group.thread.id

        async with async_session_maker() as session:
            # The newest contact is resolved after the older contact in the same batch.
            first = await personal_contact_page(session, limit=1)
            assert first["items"] == [peer] and first["next_cursor"]
            second = await personal_contact_page(session, limit=1, cursor=first["next_cursor"])
            assert [row["id"] for row in second["items"]] == [fixture.contact]
            assert second["next_cursor"] is None

            filtered = await list_contact_messages(session, peer["id"])
            assert filtered["items"] == [] and filtered["next_cursor"]
            older = await list_contact_messages(session, peer["id"], cursor=filtered["next_cursor"])
            assert older["items"] == original["items"] and older["next_cursor"] is None

        # A much deeper history must resume across requests, without exposing any
        # ambiguous contact ID or requiring a full scan for every timeline page.
        from app.models.communications.message import UnifiedMessage

        async with async_session_maker.begin() as session:
            for uid in range(201, 1101):
                instant = datetime(2026, 1, 2, tzinfo=timezone.utc) + timedelta(seconds=uid)
                session.add(
                    UnifiedMessage(
                        tenant_id=workspace.tenants[0].id,
                        contact_id=peer["id"],
                        connection_id=fixture.mail,
                        thread_id=group_thread_id,
                        channel="email",
                        original_id=f"INBOX:3:{uid}",
                        direction="inbound",
                        sender_encrypted="b@example.org",
                        recipient_encrypted="team@example.org",
                        sent_at=instant,
                        received_at=instant,
                    )
                )

        cursor = None
        for _ in range(5):
            async with async_session_maker() as session:
                partial = await personal_contact_page(session, limit=1, cursor=cursor)
                assert partial["items"] == [] and partial["next_cursor"]
                cursor = partial["next_cursor"]
        async with async_session_maker() as session:
            resumed = await personal_contact_page(session, limit=1, cursor=cursor)
            (item,) = resumed["items"]
            assert item["id"] == peer["id"] and item["display_name"] == peer["display_name"]
            following = await personal_contact_page(session, limit=1, cursor=resumed["next_cursor"])
            assert [row["id"] for row in following["items"]] == [fixture.contact]
            start = item["timeline_cursor"]
            legacy = await list_contact_messages(session, peer["id"], before_id=original["items"][0]["id"])
            assert legacy["items"] == [] and legacy["next_cursor"] is None
            assert (await list_contact_messages(session, peer["id"], channel="telegram", cursor=start))["items"] == []
            with pytest.raises(ValueError):
                await list_contact_messages(session, fixture.contact, cursor=start)

        cursor = start
        for _ in range(5):
            async with async_session_maker() as session:
                page = await list_contact_messages(session, peer["id"], limit=100, cursor=cursor)
                assert page["items"] == [] and page["next_cursor"]
                cursor = page["next_cursor"]
        async with async_session_maker() as session:
            page = await list_contact_messages(session, peer["id"], limit=100, cursor=cursor)
            assert page["items"] == original["items"] and page["next_cursor"] is None
        async with async_session_maker.begin() as session:
            account = await session.get(WorkspaceConnection, fixture.mail)
            account.is_active = False
        async with async_session_maker() as session:
            for token in (start, cursor):
                with pytest.raises(ContactUnavailable):
                    await list_contact_messages(session, peer["id"], cursor=token)
