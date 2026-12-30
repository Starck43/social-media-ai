"""DB-exempt contract tests for direct mail profile sharing, with no provider I/O."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.contacts import shared_profiles as shares


@pytest.fixture
def mail(monkeypatch):
    now = datetime.now(timezone.utc)
    account = SimpleNamespace(
        id=1,
        account_key="owner@example.invalid",
        auth_method="app_password",
        state="verified",
        is_active=True,
        config={
            "history_cursor": {"binding": "b" * 64},
            "imap_sync_state": {"INBOX": {"uidvalidity": 7, "last_uid": 10}},
        },
    )
    msg = SimpleNamespace(
        id=2,
        contact_id=99,
        direction="inbound",
        channel="email",
        is_hidden=False,
        unavailable_at=None,
        original_id="INBOX:7:9",
        content_hash="sha256:" + "1" * 64,
        updated_at=now,
        sender_encrypted="Someone <person@example.invalid>",
        recipient_encrypted="owner@example.invalid",
    )
    thread = SimpleNamespace(id=3)
    target = SimpleNamespace(id=4, pii_updated_at=1, updated_at=now)
    binding = SimpleNamespace(digest="b" * 64, folders=("INBOX",))
    monkeypatch.setattr(shares, "history_binding", lambda row: binding)
    monkeypatch.setattr(shares, "counterpart", lambda *args: (1, "email", "peer"))
    monkeypatch.setattr(shares.WorkspaceAccountPin, "from_connection", lambda row: SimpleNamespace(digest="a" * 64))
    return msg, thread, account, target


def test_positive_evidence_is_exact_and_snapshot_changes(mail):
    evidence = shares.direct_mail_evidence(*mail)
    assert (evidence.connection_id, evidence.message_id, evidence.email) == (1, 2, "person@example.invalid")
    assert evidence.account_pin == "a" * 64 and evidence.history_pin == "b" * 64
    mail[3].pii_updated_at += 1
    assert shares.direct_mail_evidence(*mail).snapshot != evidence.snapshot


@pytest.mark.parametrize(
    "change", ["outbound", "unavailable", "hidden", "other_mailbox", "epoch", "unread_uid", "revoked", "invalid_sender"]
)
def test_direct_mail_rejects_unadmitted_evidence(mail, change):
    msg, _, account, _ = mail
    if change == "outbound":
        msg.direction = "outbound"
    elif change == "unavailable":
        msg.unavailable_at = datetime.now(timezone.utc)
    elif change == "hidden":
        msg.is_hidden = True
    elif change == "other_mailbox":
        msg.recipient_encrypted = "other@example.invalid"
    elif change == "epoch":
        msg.original_id = "INBOX:8:9"
    elif change == "unread_uid":
        msg.original_id = "INBOX:7:11"
    elif change == "invalid_sender":
        msg.sender_encrypted = "postmaster"
    elif change == "revoked":
        account.config["history_cursor"]["binding"] = "other"
    with pytest.raises(shares.ShareUnavailable):
        shares.direct_mail_evidence(*mail)


@pytest.mark.asyncio
async def test_flag_default_off_cannot_read_or_grant(monkeypatch):
    monkeypatch.setattr(shares.settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
    actor = AsyncMock()
    monkeypatch.setattr(shares, "actor_identity", actor)
    with pytest.raises(PermissionError):
        await shares._authority(object())
    assert await shares.projected_shared_profiles(object(), 1) == []
    actor.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,result",
    [
        ("pending", "applied"),
        ("applied", "already_applied"),
        ("revoked", "unavailable"),
        ("expired", "unavailable"),
        ("stale", "unavailable"),
    ],
)
async def test_apply_is_idempotent_and_never_moves_source(monkeypatch, state, result, mail):
    now = datetime.now(timezone.utc)
    e = shares.direct_mail_evidence(*mail)
    row = SimpleNamespace(
        ref="uuid",
        state=state,
        expires_at=now + timedelta(hours=1),
        tenant_id=5,
        grantor_id=6,
        message_id=e.message_id,
        contact_id=4,
        source_contact_id=e.source_contact_id,
        connection_id=e.connection_id,
        peer_key=e.peer_key,
        account_pin=e.account_pin,
        history_pin=e.history_pin,
        evidence_snapshot=e.snapshot,
    )
    monkeypatch.setattr(shares, "_target", AsyncMock(return_value=mail[3]))
    monkeypatch.setattr(shares, "_evidence", AsyncMock(return_value=e))
    grant = AsyncMock(return_value=row)
    monkeypatch.setattr(shares, "_grant", grant)
    session = SimpleNamespace(flush=AsyncMock())
    if result == "unavailable":
        with pytest.raises(shares.ShareUnavailable):
            await shares._apply(session, row, key="test")
    else:
        assert await shares._apply(session, row, key="test") == result
        assert row.state == "applied"
        grant.assert_awaited_once_with(session, 5, 6, "uuid", lock=True)
    assert (row.contact_id, row.message_id) == (4, 2)
    assert session.flush.await_count == (1 if result == "applied" else 0)


def test_disabled_post_does_not_touch_database(monkeypatch):
    from contextlib import asynccontextmanager

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.web import contact_profiles

    @asynccontextmanager
    async def transaction():
        yield object()

    monkeypatch.setattr(shares.settings, "CONTACT_PROFILE_SHARING_ENABLED", False)
    monkeypatch.setattr(contact_profiles, "async_session_maker", SimpleNamespace(begin=transaction))
    monkeypatch.setattr(contact_profiles, "ensure_csrf", lambda request, token: token == "fixture")
    actor = AsyncMock()
    monkeypatch.setattr(shares, "actor_identity", actor)
    app = FastAPI()
    app.include_router(contact_profiles.router, prefix="/web")
    with TestClient(app) as client:
        response = client.post(
            "/web/contacts/profiles/grant",
            data={
                "workspace_id": 1,
                "contact_id": 2,
                "message_id": 3,
                "snapshot": "x",
                "audience": "workspace_contacts",
                "operation": "share",
                "_csrf": "fixture",
            },
        )
        assert response.status_code == 403
    actor.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_duplicate_never_returns_old_ref_and_frees_quota(monkeypatch, mail):
    e = shares.direct_mail_evidence(*mail)
    old = SimpleNamespace(
        id=17,
        state="pending",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ref="old-expired",
        grantor_id=6,
        contact_id=4,
        message_id=e.message_id,
        source_contact_id=e.source_contact_id,
        connection_id=e.connection_id,
        peer_key=e.peer_key,
        account_pin=e.account_pin,
        history_pin=e.history_pin,
        evidence_snapshot=e.snapshot,
    )
    monkeypatch.setattr(shares, "_authority", AsyncMock(return_value=(5, 6)))
    monkeypatch.setattr(shares, "_target", AsyncMock(return_value=mail[3]))
    monkeypatch.setattr(shares, "_evidence", AsyncMock(return_value=e))
    transaction = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda: [old]),
                SimpleNamespace(all=lambda: [old]),
                SimpleNamespace(all=lambda: []),
            ]
        ),
        flush=AsyncMock(),
    )
    added = []
    transaction.add = added.append
    ref = await shares.grant_shared_profile(
        transaction,
        workspace_id=5,
        message_id=e.message_id,
        contact_id=4,
        preview_snapshot=e.snapshot,
    )
    assert ref != "old-expired" and old.state == "expired"
    assert added[0].ref == ref and added[0].state == "pending"
    assert transaction.scalars.await_count == 3
    from sqlalchemy.dialects import postgresql

    lock = transaction.scalars.await_args_list[1].args[0]
    assert "FOR UPDATE SKIP LOCKED" in str(lock.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
async def test_grant_page_is_actor_and_tenant_scoped_and_reaches_older_rows():
    from sqlalchemy.dialects import postgresql

    rows = [SimpleNamespace(id=cid) for cid in range(80, 29, -1)]
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)))
    page, next_id = await shares._grant_page(session, 7, 3, before_id=81, connection_ids=[5])
    assert len(page) == 50 and next_id == 31
    sql = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
    assert 7 in sql.params.values() and 3 in sql.params.values() and 81 in sql.params.values()
    assert "tenant_id" in str(sql) and "grantor_id" in str(sql) and "id <" in str(sql)
    assert [5] in sql.params.values()


@pytest.mark.asyncio
async def test_adoption_choices_returns_only_current_positive_grants(monkeypatch):
    live, stale = SimpleNamespace(ref="live"), SimpleNamespace(ref="stale")
    monkeypatch.setattr(shares, "_authority", AsyncMock(return_value=(7, 3)))
    pager = AsyncMock(return_value=([live, stale], 5))
    monkeypatch.setattr(shares, "_grant_page", pager)
    monkeypatch.setattr(
        shares,
        "_current_choice",
        AsyncMock(
            side_effect=[
                {"ref": "live", "contact_id": 9, "label": "Chosen", "state": "pending"},
                None,
            ]
        ),
    )
    result = await shares.adoption_grant_choices(object(), before_id=10, connection_ids=[8])
    assert result == {
        "items": [{"ref": "live", "contact_id": 9, "label": "Chosen", "state": "pending"}],
        "next_before_id": 5,
    }
    assert pager.await_args.args[1:] == (7, 3) and pager.await_args.kwargs == {"before_id": 10, "connection_ids": [8]}


@pytest.mark.asyncio
async def test_export_locks_workspace_before_contact(monkeypatch):
    from app.services.contacts import workspace
    from app.services.workspace import task_surface

    calls = []

    class StopAfterLock(Exception):
        pass

    async def authority(*args, **kwargs):
        calls.append("workspace")
        return 7, 3, "owner"

    async def contact_lock(*args, **kwargs):
        calls.append("contact")
        raise StopAfterLock()

    monkeypatch.setattr(workspace, "require_contact_permission", lambda action: 7)
    monkeypatch.setattr(task_surface, "actor_identity", authority)
    monkeypatch.setattr(workspace.Contact.objects, "_locked", contact_lock)
    with pytest.raises(StopAfterLock):
        await workspace.ContactPrivacy.export_contact(9, session=object())
    assert calls == ["workspace", "contact"]


@pytest.mark.asyncio
async def test_terminal_grant_states_are_not_live_even_with_future_expiry():
    for state in ("revoked", "stale", "expired"):
        assert not shares._live_grant(
            SimpleNamespace(state=state, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        )
    assert shares._live_grant(
        SimpleNamespace(state="applied", expires_at=datetime.now(timezone.utc) - timedelta(days=1))
    )
