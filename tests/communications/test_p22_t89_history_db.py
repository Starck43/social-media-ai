"""Real plan -> job -> P15 storage -> read-time replay on isolated PostgreSQL, no provider I/O."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.email.imap_sync import ImapSyncService
from app.jobs.dispatcher import _execute_claimed
from app.models import WorkspaceConnection
from app.models.communications import UnifiedMessage
from app.models.integrations import WorkspaceConnectionSecret
from app.models.managers.job_manager import JobManager
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.communications.history_intake import BotEnvelope, BotPage, history_reader_scope
from app.services.communications.ingest import ingest_telegram_update
from app.services.execution_plan_contracts import ExecutionPlanError, Step
from app.services.task_run_correspondence import account_scope, permitted_accounts
from app.utils.crypto import encrypt_secret

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _connection(session, workspace, *, mail=False):
    key = f"{uuid4().hex}@example.invalid"
    grant = {"grant_id": str(uuid4()), "owner_user_id": workspace.user.id, "account_key": key, "active": True}
    config = {"history_intake": grant}
    if mail:
        config["imap_folders"] = ["INBOX", "Archive", "Sent"]
        grant["folders"] = ["INBOX", "Archive"]
    else:
        grant["chat_id"] = -91
    row = WorkspaceConnection(
        tenant_id=workspace.tenants[0].id,
        owner_user_id=workspace.user.id,
        platform="email" if mail else "telegram",
        provider_id="mailru_mail" if mail else "telegram",
        auth_method="app_password" if mail else "bot_token",
        schema_version=CATALOG_VERSION,
        label="synthetic",
        account_key=key,
        config=config,
        is_active=True,
        state="verified",
    )
    session.add(row)
    await session.flush()
    if mail:
        session.add(WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=encrypt_secret("synthetic")))
    return row.id


class Mailbox:
    def select(self, folder, readonly):
        assert readonly and folder in ("INBOX", "Archive")
        self.folder = folder
        self.untagged_responses = {"UIDVALIDITY": [b"4"]}
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"1" if self.folder == "INBOX" else b""]
        assert cmd == "FETCH" and args[0] == "1" and "BODY.PEEK[HEADER.FIELDS" in args[1]
        return "OK", [
            (
                b"1 (UID 1 FLAGS ())",
                b"From: sender@example.invalid\r\nTo: team@example.invalid\r\nDate: Fri, 03 Jan 2025 10:00:00 +0000\r\n\r\n",
            )
        ]

    def shutdown(self):
        pass


async def test_selected_accounts_real_job_cursor_replay_and_revocation(workspace, monkeypatch):
    for key in ("PII_INDEX_KEY", "CREDENTIALS_KEY"):
        monkeypatch.setattr(settings, key, Fernet.generate_key().decode())
    tenant_id = workspace.tenants[0].id
    instant = (datetime.now(timezone.utc) - timedelta(days=1)).replace(microsecond=0)
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            a, b, mail = [await _connection(session, workspace, mail=is_mail) for is_mail in (False, False, True)]
            unrelated = await ingest_telegram_update(
                session,
                connection_id=a,
                update={
                    "message": {
                        "chat": {"id": -92},
                        "message_id": 1,
                        "date": int(instant.timestamp()),
                        "from": {"id": 19},
                    }
                },
            )
            unrelated_id = unrelated.message.id
            step = Step(
                name="read", operation="messages.read_connected", account_scope="selected", connection_ids=(a, b, mail)
            )
            pins = await account_scope(session, tenant_id, workspace.user.id, step)
            snapshot = {"correspondence_accounts": {"read": pins}}
            assert (
                await account_scope(session, tenant_id, workspace.user.id, Step(name="read", operation=step.operation))
                == []
            )
            for tenant, actor in ((tenant_id, workspace.other_user.id), (workspace.tenants[1].id, workspace.user.id)):
                with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
                    await account_scope(session, tenant, actor, step)
                assert not await permitted_accounts(session, snapshot, tenant, actor)
        task = await api.create_task(WorkTaskCreate(title="Read approved journals"))
        plan = {
            "steps": [
                {
                    "name": "read",
                    "operation": "messages.read_connected",
                    "account_scope": "selected",
                    "connection_ids": [a, b, mail],
                },
                {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
            ],
            "trigger": {"type": "once"},
        }
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
    cursors = {a: [], b: []}

    async def bot(**kwargs):
        assert kwargs["tenant_id"] == tenant_id and kwargs["actor_id"] == workspace.user.id and kwargs["chat_id"] == -91
        cid = kwargs["connection_id"]
        cursors[cid].append(kwargs["after"])
        if kwargs["after"] == 2:
            return BotPage((), True)
        mid = kwargs["after"] + 1
        return BotPage((BotEnvelope(-91, mid, 17, instant, mid == 2),), mid == 2)

    with history_reader_scope(telegram=bot, imap=ImapSyncService(client_factory=lambda *_: Mailbox())):
        for index in range(3):
            with workspace.scope():
                admitted = await api.run_task(task.id, f"history-intake-{index}")
            job = await JobManager.claim_job(admitted.job_id)
            assert job is not None
            assert (await _execute_claimed(job))["status"] == "done"
            with workspace.scope():
                result = await api.run_results(admitted.run_id)
                refs = [ref["id"] for group in result["items"] for ref in group["messages"]]
                assert unrelated_id not in refs and len(set(refs)) == len(refs) == (3 if index == 0 else 5)
                by_id = {s["connection_id"]: s for s in result["sources"]}
                assert by_id[mail]["history_progress"] == "partial"
                assert by_id[a]["refresh"] == ("reader_required" if index == 0 else "refreshed")
    assert cursors == {a: [0, 1, 2], b: [0, 1, 2]}
    async with async_session_maker() as session, session.begin():
        stored = list(
            await session.scalars(select(UnifiedMessage).where(UnifiedMessage.connection_id.in_([a, b, mail])))
        )
        assert len(stored) == 6
        for cid in (a, b):
            assert {
                (m.original_id, m.direction, m.sent_at)
                for m in stored
                if m.connection_id == cid and m.id != unrelated_id
            } == {
                ("tg-history:-91:1", "inbound", instant),
                ("tg-history:-91:2", "outbound", instant),
            }
        mail_row = await session.get(WorkspaceConnection, mail)
        assert mail_row.config["imap_folders"] == ["INBOX", "Archive", "Sent"]
        assert mail_row.config["imap_sync_state"]["INBOX"]["last_uid"] == 1
        first = await session.get(WorkspaceConnection, a)
        first.config = {**first.config, "history_intake": {**first.config["history_intake"], "grant_id": str(uuid4())}}
        (await session.get(WorkspaceConnection, b)).is_active = False
        mail_row.account_key = "reconnected@example.invalid"
    with workspace.scope():
        replay = await api.run_results(admitted.run_id)
        assert replay["items"] == [] and replay["sources"] == []
