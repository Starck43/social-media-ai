"""Local PostgreSQL proof: F2 replacement, erasure, scope and lock ordering."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, update

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.models import Contact, SharedContactProfile, UnifiedMessage, WorkspaceConnection, WorkspaceConnectionSecret
from app.services.communications.history_intake import history_binding
from app.services.communications.ingest import IngestMessageInput, ingest
from app.services.contacts import shared_profiles as shares
from app.services.contacts.decisions import decide_local_merge, propose_local_merge
from app.services.contacts.manual_create import create_manual_contact
from app.services.contacts.shared_profiles import (
    ShareUnavailable,
    confirm_shared_profile,
    grant_shared_profile,
    preview_shared_profile,
    projected_shared_profiles,
    revoke_shared_profile,
)
from app.services.contacts.workspace import ContactPrivacy
from tests.contacts.test_p22_t183_local_decisions_enabled_db import cleanup_fixture_merge_audit  # noqa: F401
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
PEER = "peer@example.invalid"


@pytest.fixture(autouse=True)
def settings_fixture(monkeypatch):
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_INDEX_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "CONTACT_PROFILE_SHARING_ENABLED", True)
    monkeypatch.setattr(settings, "CONTACT_LOCAL_MERGE_ENABLED", True)


async def _seed(world):
    tenant = world.tenants[0].id
    owner = world.users[0]
    mailbox = "owner@example.invalid"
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
                    sender=PEER,
                    recipient=mailbox,
                    participants=(PEER, mailbox),
                    content_hash="sha256:" + "1" * 64,
                ),
            )
            assert result.contact_id != target
            return SimpleNamespace(
                tenant=tenant, target=target, source=result.contact_id, mid=result.message.id, connection=conn.id
            )


async def _call(world, function, *args, actor=0, **kwargs):
    with (
        tenant_scope(world.tenants[0].id),
        permission_scope(world.users[actor], member_grants=workspace_grants("owner")),
    ):
        async with async_session_maker.begin() as session:
            return await function(session, *args, **kwargs)


async def _grant(world, seed, snapshot=None):
    if snapshot is None:
        preview = await _call(world, preview_shared_profile, message_id=seed.mid, contact_id=seed.target)
        snapshot = preview["snapshot"]
    return await _call(
        world,
        grant_shared_profile,
        workspace_id=seed.tenant,
        message_id=seed.mid,
        contact_id=seed.target,
        preview_snapshot=snapshot,
    )


async def _confirm(world, seed, ref):
    return await _call(world, confirm_shared_profile, workspace_id=seed.tenant, grant_id=ref)


async def test_explicit_share_does_not_move_source_and_revoked_grant_does_not_block_local_merge(personal_world):
    world = personal_world
    seed = await _seed(world)
    ref = await _grant(world, seed)
    assert await _call(world, projected_shared_profiles, seed.target) == []
    assert await _confirm(world, seed, ref) == "applied"
    assert await _confirm(world, seed, ref) == "already_applied"
    assert await _call(world, projected_shared_profiles, seed.target, actor=1) == [
        {"kind": "email", "value": PEER, "verified": False, "workspace_shared": True}
    ]
    with tenant_scope(seed.tenant), permission_scope(world.users[1], member_grants=workspace_grants("owner")):
        exported = await ContactPrivacy.export_contact(seed.target)
        assert exported["shared_profiles"] == [
            {"kind": "email", "value": PEER, "verified": False, "workspace_shared": True}
        ]
    with pytest.raises(ShareUnavailable):
        await _call(world, revoke_shared_profile, workspace_id=seed.tenant, grant_id=ref, actor=1)
    await _call(world, revoke_shared_profile, workspace_id=seed.tenant, grant_id=ref)
    assert await _call(world, projected_shared_profiles, seed.target) == []
    with tenant_scope(seed.tenant), permission_scope(world.users[0], member_grants=workspace_grants("owner")):
        other = await create_manual_contact(workspace_id=seed.tenant, name="Other")
    world.merge_targets.add(other)
    review = await _call(world, propose_local_merge, seed.target, other)
    assert await _call(world, decide_local_merge, review, approve=True) == "approved"
    async with async_session_maker() as session:
        row = await session.scalar(select(SharedContactProfile).where(SharedContactProfile.ref == ref))
        assert row.state == "revoked" and row.contact_id == seed.target  # preserved audit lineage
        message = await session.get(UnifiedMessage, seed.mid)
        assert (message.contact_id, message.connection_id) == (seed.source, seed.connection)


async def test_expired_pending_key_and_quota_reclaimed_under_concurrent_replacement(personal_world):
    world = personal_world
    seed = await _seed(world)
    preview = await _call(world, preview_shared_profile, message_id=seed.mid, contact_id=seed.target)
    old = await _grant(world, seed, preview["snapshot"])
    async with async_session_maker.begin() as session:
        row = await session.scalar(select(SharedContactProfile).where(SharedContactProfile.ref == old))
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        row.expires_at = expired
        for index in range(shares.MAX_ACTIVE_PER_CONTACT - 1):
            session.add(
                SharedContactProfile(
                    ref=str(uuid4()),
                    tenant_id=row.tenant_id,
                    grantor_id=row.grantor_id,
                    connection_id=row.connection_id,
                    message_id=row.message_id,
                    contact_id=row.contact_id,
                    source_contact_id=row.source_contact_id,
                    peer_key=f"expired-fixture-{index}",
                    account_pin=row.account_pin,
                    history_pin=row.history_pin,
                    evidence_snapshot=row.evidence_snapshot,
                    state="pending",
                    expires_at=expired,
                )
            )
    a, b = await asyncio.gather(_grant(world, seed, preview["snapshot"]), _grant(world, seed, preview["snapshot"]))
    assert a == b and a != old
    async with async_session_maker() as session:
        rows = list(
            await session.scalars(select(SharedContactProfile).where(SharedContactProfile.contact_id == seed.target))
        )
        assert sum(row.state == "expired" for row in rows) == shares.MAX_ACTIVE_PER_CONTACT
        assert [row.ref for row in rows if row.state == "pending"] == [a]
    assert await _confirm(world, seed, a) == "applied"


async def test_older_grants_remain_revocable_and_cursor_cannot_cross_actor(personal_world):
    world = personal_world
    seed = await _seed(world)
    ref = await _grant(world, seed)
    async with async_session_maker.begin() as session:
        row = await session.scalar(select(SharedContactProfile).where(SharedContactProfile.ref == ref))
        # Historical stale rows are synthetic, bounded to the owned test workspace.
        for index in range(51):
            session.add(
                SharedContactProfile(
                    ref=str(uuid4()),
                    tenant_id=row.tenant_id,
                    grantor_id=row.grantor_id,
                    connection_id=row.connection_id,
                    message_id=row.message_id,
                    contact_id=row.contact_id,
                    source_contact_id=row.source_contact_id,
                    peer_key=f"stale-fixture-{index}",
                    account_pin=row.account_pin,
                    history_pin=row.history_pin,
                    evidence_snapshot=row.evidence_snapshot,
                    state="pending",
                    expires_at=row.expires_at,
                )
            )
    first = await _call(world, shares.my_grants)
    assert len(first["items"]) == 50 and first["next_before_id"]
    second = await _call(world, shares.my_grants, before_id=first["next_before_id"])
    assert ref in {item["ref"] for item in second["items"]}
    foreign = await _call(world, shares.my_grants, actor=1, before_id=first["next_before_id"])
    assert foreign["items"] == []
    await _call(world, revoke_shared_profile, workspace_id=seed.tenant, grant_id=ref)
    earlier = await _call(world, shares.my_grants, before_id=first["next_before_id"])
    assert ref not in {item["ref"] for item in earlier["items"]}


@pytest.mark.parametrize("erasure", ["source", "target", "message", "account"])
async def test_grant_pins_erased_with_scoped_fk_owner_erasure(personal_world, erasure):
    world = personal_world
    seed = await _seed(world)
    ref = await _grant(world, seed)
    await _confirm(world, seed, ref)
    async with async_session_maker.begin() as session:
        model, row_id = {
            "source": (Contact, seed.source),
            "target": (Contact, seed.target),
            "message": (UnifiedMessage, seed.mid),
            "account": (WorkspaceConnection, seed.connection),
        }[erasure]
        await session.execute(delete(model).where(model.id == row_id, model.tenant_id == seed.tenant))
    async with async_session_maker() as session:
        assert await session.scalar(select(SharedContactProfile.id).where(SharedContactProfile.ref == ref)) is None


async def test_exact_credential_generation_and_uid_epoch_invalidate_old_proof(personal_world):
    world = personal_world
    seed = await _seed(world)
    preview = await _call(world, preview_shared_profile, message_id=seed.mid, contact_id=seed.target)
    async with async_session_maker.begin() as session:
        await session.execute(
            update(WorkspaceConnectionSecret)
            .where(WorkspaceConnectionSecret.connection_id == seed.connection)
            .values(secret_encrypted="synthetic-replaced", updated_at=datetime.now(timezone.utc) + timedelta(seconds=1))
        )
    with pytest.raises(ShareUnavailable):
        await _grant(world, seed, preview["snapshot"])
    ref = await _grant(world, seed)
    await _confirm(world, seed, ref)
    async with async_session_maker.begin() as session:
        account = await session.get(WorkspaceConnection, seed.connection)
        account.config = {**account.config, "imap_sync_state": {"INBOX": {"uidvalidity": 8, "last_uid": 9}}}
    assert await _call(world, projected_shared_profiles, seed.target) == []
    with pytest.raises(ShareUnavailable):
        await _call(
            world,
            shares.resolve_shared_contact_profile,
            grant_id=ref,
            expected_workspace_id=seed.tenant,
            expected_principal_id=world.users[0].id,
        )
    async with async_session_maker.begin() as session:
        await session.execute(
            delete(WorkspaceConnectionSecret).where(WorkspaceConnectionSecret.connection_id == seed.connection)
        )
    assert await _call(world, projected_shared_profiles, seed.target) == []


async def test_concurrent_export_waits_workspace_before_contact_while_confirmation_runs(personal_world, monkeypatch):
    world = personal_world
    seed = await _seed(world)
    ref = await _grant(world, seed)
    workspace_locked, release, contact_locked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_authority = shares._authority
    original_locked = Contact.objects._locked

    async def authority(session, *, write=False, allow_disabled=False):
        result = await original_authority(session, write=write, allow_disabled=allow_disabled)
        if write:
            workspace_locked.set()
            await release.wait()
        return result

    async def locked(contact_id, session):
        contact_locked.set()
        return await original_locked(contact_id, session)

    monkeypatch.setattr(shares, "_authority", authority)
    monkeypatch.setattr(Contact.objects, "_locked", locked)

    async def export():
        with tenant_scope(seed.tenant), permission_scope(world.users[1], member_grants=workspace_grants("owner")):
            return await ContactPrivacy.export_contact(seed.target)

    confirm_task = asyncio.create_task(_confirm(world, seed, ref))
    export_task = None
    try:
        await asyncio.wait_for(workspace_locked.wait(), timeout=10)
        export_task = asyncio.create_task(export())
        await asyncio.sleep(0.15)
        # Old contact-first export would reach this lock while the confirm held Tenant.
        assert not contact_locked.is_set()
    finally:
        release.set()
        tasks = [confirm_task] + ([export_task] if export_task is not None else [])
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
    assert results[0] == "applied" and results[1]["shared_profiles"][0]["value"] == PEER


async def test_membership_restoration_does_not_restore_grant(personal_world):
    from app.models import TenantUser

    world = personal_world
    seed = await _seed(world)
    preview = await _call(world, preview_shared_profile, message_id=seed.mid, contact_id=seed.target)
    ref = await _grant(world, seed, preview["snapshot"])
    assert await _confirm(world, seed, ref) == "applied"
    assert await _call(world, projected_shared_profiles, seed.target, actor=1)
    for active in (False, True):
        async with async_session_maker.begin() as session:
            row = await session.scalar(
                select(TenantUser).where(TenantUser.tenant_id == seed.tenant, TenantUser.user_id == world.users[0].id)
            )
            row.is_active = active
        assert await _call(world, projected_shared_profiles, seed.target, actor=1) == []
    with pytest.raises(ShareUnavailable):
        await _grant(world, seed, preview["snapshot"])
    with pytest.raises(ShareUnavailable):
        await _call(
            world,
            shares.resolve_shared_contact_profile,
            grant_id=ref,
            expected_workspace_id=seed.tenant,
            expected_principal_id=world.users[0].id,
        )


async def test_stale_applied_slot_can_be_reapproved_and_removed_grantor_cannot_block_merge(personal_world):
    from app.models import TenantUser
    from app.services.contacts.decisions import search_local_merge_choices

    world = personal_world
    seed = await _seed(world)
    old = await _grant(world, seed)
    assert await _confirm(world, seed, old) == "applied"
    choices = await _call(world, search_local_merge_choices, query=str(seed.target), actor=1)
    assert choices["items"] == []

    async def set_membership(active):
        async with async_session_maker.begin() as session:
            row = await session.scalar(
                select(TenantUser).where(TenantUser.tenant_id == seed.tenant, TenantUser.user_id == world.users[0].id)
            )
            row.is_active = active

    await set_membership(False)
    try:
        choices = await _call(world, search_local_merge_choices, query=str(seed.target), actor=1)
        assert [item["id"] for item in choices["items"]] == [seed.target]
        assert await _call(world, projected_shared_profiles, seed.target, actor=1) == []
    finally:
        await set_membership(True)
    fresh = await _grant(world, seed)
    assert fresh != old
    assert await _confirm(world, seed, fresh) == "applied"
    with pytest.raises(ShareUnavailable):
        await _confirm(world, seed, old)
    await set_membership(False)
    try:
        with tenant_scope(seed.tenant), permission_scope(world.users[1], member_grants=workspace_grants("owner")):
            other = await create_manual_contact(workspace_id=seed.tenant, name="Other")
        world.merge_targets.add(other)
        review = await _call(world, propose_local_merge, seed.target, other, actor=1)
        assert await _call(world, decide_local_merge, review, approve=True, actor=1) == "approved"
    finally:
        await set_membership(True)


@pytest.mark.parametrize("operation", ["confirm", "revoke"])
async def test_grant_mutation_does_not_deadlock_parent_cascade(personal_world, monkeypatch, operation):
    world = personal_world
    seed = await _seed(world)
    ref = await _grant(world, seed)
    entered = asyncio.Event()
    original_target = shares._target
    original_grant = shares._grant

    async def target(*args, **kwargs):
        entered.set()
        return await original_target(*args, **kwargs)

    async def grant(*args, **kwargs):
        entered.set()
        return await original_grant(*args, **kwargs)

    if operation == "confirm":
        monkeypatch.setattr(shares, "_target", target)
        action = _confirm(world, seed, ref)
    else:
        monkeypatch.setattr(shares, "_grant", grant)
        action = _call(world, revoke_shared_profile, workspace_id=seed.tenant, grant_id=ref)

    async def erase():
        async with async_session_maker.begin() as session:
            await session.scalar(select(Contact.id).where(Contact.id == seed.target).with_for_update())
            mutation = asyncio.create_task(action)
            try:
                await asyncio.wait_for(entered.wait(), timeout=10)
                await session.execute(delete(Contact).where(Contact.id == seed.target))
            except BaseException:
                mutation.cancel()
                await asyncio.gather(mutation, return_exceptions=True)
                raise
        return await asyncio.gather(mutation, return_exceptions=True)

    (result,) = await asyncio.wait_for(erase(), timeout=15)
    if operation == "confirm":
        assert isinstance(result, ShareUnavailable), repr(result)
    else:
        assert result is None or isinstance(result, ShareUnavailable), repr(result)
    async with async_session_maker() as session:
        assert await session.scalar(select(SharedContactProfile.id).where(SharedContactProfile.ref == ref)) is None


async def test_inverse_refuses_populated_shared_profiles(personal_world):
    import runpy
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    inverse = runpy.run_path(
        str(Path(__file__).resolve().parents[2] / "migrations/current/0014_p22t183f2_shared_contact_profiles.py")
    )["downgrade"]

    def downgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            inverse()

    seed = await _seed(personal_world)
    ref = await _grant(personal_world, seed)
    async with async_session_maker() as session:
        with pytest.raises(RuntimeError, match="shared_contact_profiles_inverse_refused"):
            await (await session.connection()).run_sync(downgrade)
        row = await session.scalar(select(SharedContactProfile).where(SharedContactProfile.ref == ref))
        assert row is not None and row.state == "pending"
        await session.rollback()


@pytest.mark.parametrize("operation", ["grant", "confirm"])
async def test_evidence_writer_locks_imap_connection_before_message(personal_world, operation):
    from sqlalchemy import text

    world = personal_world
    seed = await _seed(world)
    preview = await _call(world, preview_shared_profile, message_id=seed.mid, contact_id=seed.target)
    existing = await _grant(world, seed, preview["snapshot"]) if operation == "confirm" else None

    async def write_share():
        if existing is None:
            return await _grant(world, seed, preview["snapshot"])
        return await _confirm(world, seed, existing)

    writer = None
    try:
        async with async_session_maker.begin() as session:
            await session.scalar(
                select(WorkspaceConnection.id).where(WorkspaceConnection.id == seed.connection).with_for_update()
            )
            writer = asyncio.create_task(write_share())
            async with asyncio.timeout(10):
                while not await session.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                    )
                ):
                    assert not writer.done()
                    await asyncio.sleep(0.01)
            # An IMAP sync can touch this message while holding the connector.
            # Before the connector-first fix, the writer already locked it.
            message = await session.scalar(
                select(UnifiedMessage).where(UnifiedMessage.id == seed.mid).with_for_update(nowait=True)
            )
            message.is_hidden = True
        with pytest.raises(ShareUnavailable):
            await asyncio.wait_for(writer, timeout=10)
    finally:
        if writer is not None:
            if not writer.done():
                writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
    async with async_session_maker() as session:
        refs = (
            await session.scalars(
                select(SharedContactProfile.ref).where(SharedContactProfile.contact_id == seed.target)
            )
        ).all()
        assert refs == ([existing] if existing is not None else [])
