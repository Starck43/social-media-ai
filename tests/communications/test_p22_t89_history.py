"""Synthetic, no-socket contracts for explicit correspondence intake."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from starlette.datastructures import FormData

from app.core.config import settings
from app.core.pii import encrypt_pii
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.email.imap_sync import ImapSyncService
from app.models import WorkspaceConnection
from app.models.integrations import WorkspaceConnectionSecret
from app.services import task_run_correspondence as correspondence
from app.services.communications import history_intake as history
from app.services.task_editor_drafts import clean_fields
from app.utils.crypto import encrypt_secret
from app.web import task_editor
from tests.integrations.test_p15_t01_imap_unit import _FakeImapServerClient, _InMemoryImapDbSession

__source_only__ = True
END = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def synthetic(monkeypatch):
    for name in ("PII_ENCRYPTION_KEYS", "PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, name, Fernet.generate_key().decode())
    monkeypatch.setattr(history, "get_current_user", lambda: SimpleNamespace(id=7))
    monkeypatch.setattr(history, "require_message_permission", lambda action: 1)


class _Session(_InMemoryImapDbSession):
    @asynccontextmanager
    async def begin_nested(self):
        savepoint = super().begin_nested()
        try:
            yield savepoint
        except BaseException:
            await savepoint.rollback()
            raise
        else:
            await savepoint.commit()


def connection(cid=1, *, mail=False):
    key = f"synthetic{cid}@example.invalid"
    consent = {"grant_id": str(uuid4()), "owner_user_id": 7, "account_key": key, "active": True}
    config = {"history_intake": consent}
    if mail:
        config["imap_folders"] = ["INBOX", "Archive", "Sent"]
        consent["folders"] = ["INBOX", "Archive"]
    else:
        consent["chat_id"] = -1234
    return WorkspaceConnection(
        id=cid,
        tenant_id=1,
        owner_user_id=7,
        account_key=key,
        config=config,
        state="verified",
        is_active=True,
        platform="email" if mail else "telegram",
        provider_id="mailru_mail" if mail else "telegram",
        auth_method="app_password" if mail else "bot_token",
        schema_version=CATALOG_VERSION,
        label="test",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"chat_id": True},
        {"chat_id": 0},
        {"account_key": "other"},
        {"active": False},
        {"owner_user_id": 8},
        {"grant_id": "bad"},
    ],
)
def test_no_implicit_authority(change):
    row = connection()
    row.config["history_intake"].update(change)
    with pytest.raises(history.HistoryUnavailable):
        history.history_binding(row)
    row.config = {}
    assert history.history_binding(row) is None


def item(mid=1, chat=-1234):
    return history.BotEnvelope(chat, mid, 22, END - timedelta(minutes=1), mid == 2)


@pytest.mark.parametrize(
    "items",
    [
        (item(2), item(1)),
        (item(1), item(1)),
        (item(chat=-999),),
        (item(0),),
        (),
        ({"text": "no"},),
        tuple(item(i) for i in range(1, 102)),
    ],
)
def test_reject_entire_untrusted_page(items):
    with pytest.raises(history.HistoryUnavailable):
        history.validate_page(history.BotPage(items, False), chat_id=-1234, after=0, end=END)


@pytest.mark.asyncio
async def test_bot_page_replay_fencing_and_provenance(monkeypatch):
    db = _Session()
    row = connection()
    db.add(row)
    binding = history.history_binding(row)
    assert await history.refresh_history(db, row, binding, end=END) == "reader_required"
    reader = AsyncMock(
        side_effect=[
            history.BotPage((item(),), False),
            history.BotPage((item(2), item(3, -22)), True),
            history.BotPage((item(2),), True),
            history.BotPage((item(), item(2)), True),
        ]
    )
    with tenant_scope(1), history.history_reader_scope(telegram=reader):
        assert await history.refresh_history(db, row, binding, end=END) == "partial"
        assert row.config["history_cursor"]["after"] == 1
        with pytest.raises(history.HistoryUnavailable):
            await history.refresh_history(db, row, binding, end=END)
        assert len(db.messages) == 1 and row.config["history_cursor"]["after"] == 1
        assert await history.refresh_history(db, row, binding, end=END) == "refreshed"
        row.config = {**row.config, "history_cursor": {}}
        assert await history.refresh_history(db, row, binding, end=END) == "refreshed"
        assert [call.kwargs["after"] for call in reader.await_args_list] == [0, 1, 1, 0]
        assert all(
            call.kwargs["chat_id"] == -1234 and call.kwargs["connection_id"] == row.id
            for call in reader.await_args_list
        )
        assert [(m.connection_id, m.original_id, m.direction, m.sent_at) for m in db.messages] == [
            (1, "-1234:1", "inbound", item().sent_at),
            (1, "-1234:2", "outbound", item().sent_at),
        ]
        monkeypatch.setattr(history, "get_current_user", lambda: SimpleNamespace(id=8))
        with pytest.raises(history.HistoryUnavailable):
            await history.refresh_history(db, row, binding, end=END)
        assert reader.await_count == 4


@pytest.mark.asyncio
async def test_imap_bounded_resume_empty_later_folder_failure_and_policy(monkeypatch):
    db = _Session()
    row = connection(mail=True)
    db.add(row)
    db.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=encrypt_secret("synthetic")))
    binding = history.history_binding(row)
    headers = b"From: sender@example.invalid\r\nTo: synthetic1@example.invalid\r\nDate: Wed, 04 Nov 2026 10:00:00 +0000\r\n\r\n"
    folders = {
        "INBOX": {"uidvalidity": 11, "messages": {1: (b"", headers), 2: (b"", headers)}},
        "Archive": {"uidvalidity": 12, "messages": {}},
    }
    service = ImapSyncService(client_factory=lambda *_: _FakeImapServerClient(folders))
    monkeypatch.setattr(history, "PAGE_LIMIT", 1)
    with tenant_scope(1), history.history_reader_scope(imap=service):
        assert await history.refresh_history(db, row, binding, end=END) == "partial"
        assert row.config["imap_sync_state"]["INBOX"]["last_uid"] == 1
        await history.refresh_history(db, row, binding, end=END)
        assert row.config["imap_sync_state"]["INBOX"]["last_uid"] == 2
        folders["Archive"]["messages"] = {4: (b"", headers)}
        assert await history.refresh_history(db, row, binding, end=END) == "refreshed"
        await history.refresh_history(db, row, binding, end=END)
        assert {m.original_id for m in db.messages} == {"INBOX:11:1", "INBOX:11:2", "Archive:12:4"}
        assert len(db.messages) == 3
        assert row.config["imap_folders"] == ["INBOX", "Archive", "Sent"]

        class Failed(_FakeImapServerClient):
            def uid(self, cmd, *args):
                if cmd == "SEARCH":
                    return "NO", [b""]
                raise AssertionError("no fetch after failed SEARCH")

        folders["INBOX"]["uidvalidity"] = 22
        failed = ImapSyncService(client_factory=lambda *_: Failed(folders))
        with history.history_reader_scope(imap=failed):
            assert await history.refresh_history(db, row, binding, end=END) == "partial"
        assert all(m.unavailable_at is None for m in db.messages)
        assert row.config["imap_sync_state"]["INBOX"]["uidvalidity_reset_pending"]
        await history.refresh_history(db, row, binding, end=END)
        assert row.config["imap_sync_state"]["INBOX"]["last_uid"] == 1
        await history.refresh_history(db, row, binding, end=END)
        assert row.config["imap_sync_state"]["INBOX"]["last_uid"] == 2
        assert not row.config["imap_sync_state"]["INBOX"].get("uidvalidity_reset_pending")


@pytest.mark.asyncio
async def test_explicit_multiselect_draft_reopen_and_no_empty_default(monkeypatch):
    monkeypatch.setattr(task_editor, "_allowed", lambda *_: True)
    scope = AsyncMock(return_value=[{"id": 11}, {"id": 22}])
    monkeypatch.setattr(correspondence, "account_scope", scope)
    form = FormData(
        [
            ("task_type", "mail"),
            ("mail_select", "selected"),
            ("mail_connection_ids", "11"),
            ("mail_connection_ids", "22"),
        ]
    )
    draft = clean_fields(form)
    assert draft["mail_connection_ids"] == ["11", "22"]
    plan, _ = await task_editor.mail_plan(object(), (1, 7, "owner"), draft)
    assert plan["steps"][0]["account_scope"] == "selected"
    assert scope.await_args.args[-1].connection_ids == (11, 22)
    stored = SimpleNamespace(
        definition_encrypted=encrypt_pii(json.dumps({"plan": plan, "methodology": {"scenarios": {}}}))
    )
    assert task_editor._decode_editor_plan(stored)["mail_connection_ids"] == ["11", "22"]
    for raw in ([], ["1", "1"], ["-1"], ["12.0"], ["9" * 20]):
        with pytest.raises(ValueError, match="mail_connection_required"):
            await task_editor.mail_plan(object(), (1, 7, "owner"), {"mail_connection_ids": raw})
    with pytest.raises(ValueError, match="mail_connection_required"):
        await task_editor.mail_plan(object(), (1, 7, "owner"), FormData([("task_type", "mail")]))


@pytest.mark.asyncio
async def test_runtime_bounded_rows_rechecks_grant_and_never_uses_unrelated_chat(monkeypatch):
    from app.models.managers import unified_message_manager
    from app.services.execution_plan_contracts import Step

    monkeypatch.setattr(unified_message_manager, "require_message_permission", lambda action: 1)
    row = connection()
    step = Step(
        name="read",
        operation="messages.read_connected",
        account_scope="selected",
        connection_ids=(row.id,),
        max_items=1,
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=[row]))
    accounts = await correspondence.account_scope(session, 1, 7, step)
    row.config["history_cursor"] = {"binding": accounts[0]["history_pin"], "message_ids": [1, 2], "after": 2}
    snapshot = {"correspondence_accounts": {"read": accounts}}
    stored = SimpleNamespace(admitted_inputs_encrypted=encrypt_pii(json.dumps(snapshot)))
    context = SimpleNamespace(
        tenant_id=1, principal_id=7, run_id=1, effective_at=END, plan=SimpleNamespace(dry_run=False)
    )
    session.scalar = AsyncMock(side_effect=[stored, row, stored, row])
    session.scalars = AsyncMock(
        return_value=[SimpleNamespace(id=n, connection_id=row.id, thread_id=10) for n in (2, 1)]
    )
    output = await correspondence.read_connected(session, context, step, {}, ())
    assert output.output == [[row.id, 2, 10]] and output.coverage[0]["history_progress"] == "partial"
    sql = session.scalars.await_args.args[0].compile()
    assert "-1234:" in sql.params.values() and [1, 2] in sql.params.values()
    assert "subject_encrypted" not in str(sql) and "content_hash" not in str(sql)
    row.config["history_intake"]["grant_id"] = str(uuid4())
    denied = await correspondence.read_connected(session, context, step, {}, ())
    assert not denied.output and denied.coverage[0]["status"] == "unavailable" and session.scalars.await_count == 1
    session.scalars = AsyncMock(return_value=[row])
    assert await correspondence.permitted_accounts(session, snapshot, 1, 7) == set()


def test_folder_scope_cannot_widen_policy_or_switch_account():
    row = connection(mail=True)
    row.config["history_intake"]["folders"] = ["Other"]
    with pytest.raises(history.HistoryUnavailable):
        history.history_binding(row)
    row.config["history_intake"]["folders"] = ["INBOX"]
    row.config["account_login"] = "other@example.invalid"
    with pytest.raises(history.HistoryUnavailable):
        history.history_binding(row)


@pytest.mark.parametrize("mail", [True, False])
def test_revoking_or_reassigning_a_journal_never_restores_legacy_access(mail):
    row = connection(mail=mail)
    binding = history.history_binding(row)
    row.config["history_cursor"] = {"account": binding.account_pin, "binding": binding.digest}
    consent = row.config.pop("history_intake")
    with pytest.raises(history.HistoryUnavailable):
        history.history_binding(row)
    row.account_key = "new@example.invalid"
    row.config["history_intake"] = {**consent, "account_key": row.account_key}
    with pytest.raises(history.HistoryUnavailable):
        history.history_binding(row)


def test_mail_picker_only_renders_eligible_accounts_and_keeps_multiselect():
    from app.web.deps import templates

    from bs4 import BeautifulSoup

    html = templates.env.get_template("web/_task_editor_automation.html").render(
        task_type="mail",
        human_fields=True,
        selected_sources=[],
        timezone_name="UTC",
        values={"mail_connection_ids": ["2", "3"]},
        automation={
            "platforms": {},
            "sources": [],
            "scenarios": [],
            "connections": [
                {"id": cid, "is_correspondence": cid != 4, "label": f"user-{cid}", "account_key": f"synthetic-{cid}"}
                for cid in range(1, 5)
            ],
        },
    )
    panel = BeautifulSoup(html, "html.parser").select_one('[data-task-inputs="messages.read_connected"]')
    assert len(panel.select('[name="mail_connection_ids"]')) == 3
    assert "synthetic-4" not in panel.get_text() and not panel.select_one('[value="1"][checked]')
    assert [row["value"] for row in panel.select("input[checked]")] == ["2", "3"]
    assert len(panel.select(".sc-choice-circle")) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("history_first", [False, True])
async def test_bot_live_history_one_identity_edits_deletes_and_counters(history_first):
    from app.services.communications.ingest import ingest_telegram_update

    session = _Session()
    row, other = connection(), connection(2)
    session.add(row)
    session.add(other)
    native = {
        "chat": {"id": -1234},
        "message_id": 1,
        "from": {"id": 22},
        "date": int(item().sent_at.timestamp()),
        "text": "synthetic private body",
    }

    async def live(conn, kind="message"):
        return await ingest_telegram_update(session, connection_id=conn.id, update={kind: native})

    binding = history.history_binding(row)
    reader = AsyncMock(
        side_effect=[
            history.BotPage((item(),), False),
            history.BotPage((item(2),), True),
            history.BotPage((item(), item(2)), True),
        ]
    )
    with tenant_scope(1), history.history_reader_scope(telegram=reader):
        separate = await live(other)
        if not history_first:
            first = await live(row)
            digest = first.message.content_hash
        assert await history.refresh_history(session, row, binding, end=END) == "partial"
        if history_first:
            first = await live(row)
            assert not first.created
        else:
            assert first.message.content_hash == digest
        assert len(session.messages) == 2 and len(session.threads) == 2
        assert history.bot_membership(row, binding) == ([first.message.id], False)
        assert first.message.id != separate.message.id
        assert first.message.original_id == separate.message.original_id == "-1234:1"
        assert first.thread.message_count == 1 and first.thread.unread_count == 1
        native["text"] = "synthetic edited body"
        edit = await live(row, "edited_message")
        assert edit.message.id == first.message.id and not edit.created
        assert await history.refresh_history(session, row, binding, end=END) == "refreshed"
        assert first.thread.message_count == 2 and first.thread.unread_count == 1
        assert len(session.messages) == 3
        assert await live(row, "deleted_message") is None
        assert first.message.unavailable_at and not separate.message.unavailable_at
        row.config = {**row.config, "history_cursor": {}}
        assert await history.refresh_history(session, row, binding, end=END) == "refreshed"
        assert first.message.unavailable_at and not separate.message.unavailable_at
        assert first.thread.message_count == 2 and first.thread.unread_count == 1
        assert len(session.messages) == 3 and reader.await_count == 3
        delayed = await live(row, "edited_message")
        assert not delayed.created and delayed.message.unavailable_at and delayed.message.id == first.message.id
        assert "synthetic" not in repr(row.config["history_cursor"])
        assert history.bot_membership(row, binding) == ([session.messages[-1].id], False)
        assert not first.message.id in row.config["history_cursor"]["message_ids"]


def test_membership_is_grant_bound_and_fails_closed():
    row = connection()
    binding = history.history_binding(row)
    row.config["history_cursor"] = {"binding": binding.digest, "message_ids": [41, 42], "truncated": True}
    assert history.bot_membership(row, binding) == ([41, 42], True)
    row.config["history_intake"]["grant_id"] = str(uuid4())
    assert history.bot_membership(row, history.history_binding(row)) == ([], False)
    for invalid in ([True], [1, 1], [0], list(range(1, history.JOURNAL_LIMIT + 2))):
        row.config["history_cursor"]["message_ids"] = invalid
        with pytest.raises(history.HistoryUnavailable):
            history.bot_membership(row, binding)


@pytest.mark.asyncio
async def test_bot_projection_rolls_but_cursor_keeps_progress(monkeypatch):
    monkeypatch.setattr(history, "JOURNAL_LIMIT", 1)
    session = _Session()
    row = connection()
    session.add(row)
    binding = history.history_binding(row)
    reader = AsyncMock(side_effect=[history.BotPage((item(),), False), history.BotPage((item(2),), True)])
    with tenant_scope(1), history.history_reader_scope(telegram=reader):
        await history.refresh_history(session, row, binding, end=END)
        assert history.bot_membership(row, binding) == ([session.messages[0].id], False)
        await history.refresh_history(session, row, binding, end=END)
        assert history.bot_membership(row, binding) == ([session.messages[1].id], True)
    assert row.config["history_cursor"]["after"] == 2
    assert len(session.messages) == 2
