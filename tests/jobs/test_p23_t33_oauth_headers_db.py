"""Real task publication, worker, encrypted renewal and IMAP cursor with synthetic provider I/O."""

import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.email import imap_sync
from app.integrations.oauth.service import decode_secret_bundle, encode_secret_bundle
from app.jobs.dispatcher import _execute_claimed
from app.models import (
    ActionAuditEvent,
    Tenant,
    TenantUser,
    UnifiedMessage,
    User,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
)
from app.models.managers.job_manager import JobManager
from app.models.planner.task_run import TaskRun
from app.services import task_run_worker
from app.services.connections import provider_oauth as oauth
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.task_source_eligibility import eligible_sources
from tests.shared.execution_plan_payloads import mail_plan
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]
LOGIN = "synthetic@example.test"
TOKEN = "fixture-renewed-access"
REFRESH = "fixture-refresh-token"
ROTATED = "fixture-rotated-refresh"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "MAIL", "CALENDAR"):
        monkeypatch.setattr(settings, f"YANDEX_{kind}_CLIENT_ID", f"fixture-{kind.lower()}")
    monkeypatch.setattr(settings, "YANDEX_MAIL_CLIENT_SECRET", "fixture-secret")


@contextmanager
def actor(world, user=0, tenant=0):
    with (
        tenant_scope(world.tenants[tenant].id),
        permission_scope(world.users[user], member_grants=workspace_grants("manager" if tenant else "owner")),
    ):
        yield


@pytest.fixture
async def world(personal_world, monkeypatch):
    data = personal_world
    tenants = [t.id for t in data.tenants]
    data.calls = []
    data.uids = [7]
    data.oversized = False
    data.reject_imap = False
    data.refuse_refresh = False

    async def refresh(url, *, data: dict, **kwargs):
        assert url == "https://oauth.yandex.ru/token" and data["grant_type"] == "refresh_token"
        assert data["client_id"] == "fixture-mail" and data["refresh_token"] == REFRESH
        personal_world.calls.append("refresh")
        if personal_world.refuse_refresh:
            return 400, {"error_description": REFRESH}
        return 200, {
            "access_token": TOKEN,
            "refresh_token": ROTATED,
            "scope": oauth.YANDEX_MAIL_SCOPE,
            "expires_in": 7200,
        }

    def target(host, port, *, policy):
        assert (host, port) == ("imap.yandex.ru", 993)
        return SimpleNamespace(host=host, addresses=["203.0.113.10"])

    class IMAP:
        untagged_responses = {"UIDVALIDITY": [b"431"]}

        def __init__(self, host, address):
            assert (host, address) == ("imap.yandex.ru", "203.0.113.10")

        def authenticate(self, method, callback):
            assert method == "XOAUTH2" and callback(b"") == f"user={LOGIN}\x01auth=Bearer {TOKEN}\x01\x01".encode()
            data.calls.append(method)
            return "OK", []

        def select(self, folder, *, readonly):
            assert folder in {'"Archive"', "Archive"} and readonly is True
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "SEARCH":
                assert args[0] is None and args[1] in {"SINCE", "UID 1:*"}
                return "OK", [" ".join(map(str, data.uids)).encode()]
            assert command == "FETCH" and "BODY.PEEK[HEADER.FIELDS" in args[1]
            assert args[1].endswith("<0.8193>)" if "FLAGS" in args[1] else "<0.8192>)")
            data.calls.append("fetch")
            if data.reject_imap:
                return "NO", [b"[AUTHENTICATIONFAILED] " + TOKEN.encode()]
            out = []
            for raw in args[0].split(","):
                uid = int(raw)
                assert uid in data.uids
                header = (
                    f"From: Sender <author@example.test>\r\nSubject: Header example\r\n"
                    f"Message-ID: <mail{uid}@example.test>\r\n\r\n"
                ).encode()
                out.append((f"1 (UID {uid} FLAGS ())".encode(), b"x" * 8193 if data.oversized else header))
            return "OK", out

        def shutdown(self):
            data.calls.append("closed")

    monkeypatch.setattr(oauth, "post_oauth_form", refresh)
    monkeypatch.setattr(imap_sync, "_PinnedIMAP", IMAP)
    monkeypatch.setattr(imap_sync, "acquire_outbound_target", target)
    with actor(data):
        async with async_session_maker() as session, session.begin():
            row = WorkspaceConnection(
                tenant_id=tenants[0],
                owner_user_id=data.users[0].id,
                platform="email",
                provider_id="yandex_mail",
                auth_method="oauth2",
                schema_version=CATALOG_VERSION,
                account_key=LOGIN,
                label="Mail fixture",
                config={"account_login": LOGIN, "imap_folders": ["INBOX", "Archive"]},
                is_active=True,
                state="verified",
            )
            session.add(row)
            await session.flush()
            data.mailbox = row.id
            session.add(
                WorkspaceConnectionSecret(
                    connection_id=row.id,
                    secret_encrypted=encode_secret_bundle(
                        access_token="expired-token",
                        refresh_token=REFRESH,
                        expires_at=datetime.now(UTC) - timedelta(hours=1),
                        scope=oauth.YANDEX_MAIL_SCOPE,
                        client_id="fixture-mail",
                    ),
                )
            )
    try:
        yield data
    finally:
        with tenant_scope(bypass=True), operator_permission_scope():
            async with async_session_maker() as session, session.begin():
                await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
                await session.execute(delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_(tenants)))
            for tenant_id in tenants:
                await Tenant.objects.delete_by_id(tenant_id)
            for user in data.users:
                await User.objects.delete_by_id(user.id)
            async with async_session_maker() as session:
                for model in (ActionAuditEvent, TaskRun, UnifiedMessage, WorkspaceConnection):
                    assert await session.scalar(select(model.id).where(model.tenant_id.in_(tenants)).limit(1)) is None
                assert await session.get(WorkspaceConnectionSecret, data.mailbox) is None


async def admit(world):
    with actor(world):
        options = await eligible_sources("mail")
        assert options["destinations"] == [] and REFRESH not in repr(options)
        by_folder = {item["binding"]["path"]: item["binding"] for item in options["sources"]}
        assert set(by_folder) == {"Archive", "INBOX"}
        binding = by_folder["Archive"]
        assert binding["capability"] == "yandex_mail.headers.read" and binding["resource_id"] == world.mailbox
        plan = mail_plan(world.mailbox, binding["credential_pin"]["digest"])
        plan["bindings"] = [{"name": "inbox", **binding}]
        task = await task_service.create(CreateTask(title="Collect synthetic headers"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(plan))
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="initial")
        assert not world.calls
        return receipt


async def dispatch(receipt):
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None
    return (await _execute_claimed(job))["status"]


async def test_folder_choice_to_stored_header_refresh_and_restart(world, caplog):
    for user, tenant in ((1, 0), (0, 1)):
        with actor(world, user=user, tenant=tenant):
            assert (await eligible_sources("mail"))["sources"] == []
    first = await admit(world)
    assert await dispatch(first) == "done"
    with actor(world):
        replay = await task_run_service.admit_manual(
            first.task_id, expected_revision=first.revision, request_key="restart"
        )
    assert await dispatch(replay) == "done"
    assert world.calls == ["refresh", "XOAUTH2", "fetch", "closed", "XOAUTH2", "fetch", "closed"]
    with actor(world):
        for receipt, created in ((first, 1), (replay, 0)):
            result = await task_run_service.results(receipt.run_id)
            assert result["sources"][0]["created"] == created
            assert result["sources"][0]["count"] == 1 and len(result["items"]) == 1
            assert all(value not in repr(result) for value in (TOKEN, REFRESH))
        async with async_session_maker() as session:
            secret = await session.get(WorkspaceConnectionSecret, world.mailbox)
            assert decode_secret_bundle(secret.secret_encrypted)["access_token"] == TOKEN
            message = (
                await session.scalars(select(UnifiedMessage).where(UnifiedMessage.connection_id == world.mailbox))
            ).one()
            assert (message.original_id, message.subject_encrypted, message.is_read) == (
                "Archive:431:7",
                "Header example",
                False,
            )
    assert TOKEN not in caplog.text and REFRESH not in caplog.text


@pytest.mark.parametrize("loss", ["disconnect", "membership", "refresh", "scope"])
async def test_queued_header_read_loses_authority_before_imap(world, loss, caplog):
    receipt = await admit(world)
    with actor(world):
        async with async_session_maker() as session, session.begin():
            if loss == "disconnect":
                (await session.get(WorkspaceConnection, world.mailbox)).is_active = False
            elif loss == "membership":
                (await session.get(TenantUser, world.memberships[0].id)).is_active = False
            elif loss == "scope":
                (await session.get(WorkspaceConnectionSecret, world.mailbox)).secret_encrypted = encode_secret_bundle(
                    access_token=TOKEN,
                    refresh_token=REFRESH,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    scope="login:email mail:smtp",
                    client_id="fixture-mail",
                )
            else:
                world.refuse_refresh = True
        if loss in {"scope", "disconnect"}:
            assert not (await eligible_sources("mail"))["sources"]
    assert await dispatch(receipt) == "failed"
    assert world.calls == (["refresh"] if loss == "refresh" else [])
    with tenant_scope(world.tenants[0].id):
        async with async_session_maker() as session:
            run = await session.get(TaskRun, receipt.run_id)
            if loss in {"refresh", "scope"}:
                assert run.result["code"] == "reauth_required" and run.result["auth_provider"] == "yandex_mail"
            assert (
                await session.scalar(select(UnifiedMessage.id).where(UnifiedMessage.connection_id == world.mailbox))
                is None
            )
            assert TOKEN not in repr(run.result) + caplog.text and REFRESH not in repr(run.result) + caplog.text


async def test_incremental_imap_sync_keeps_the_configured_folder_and_cursor(world):
    with actor(world):
        for expected in (1, 0):
            async with async_session_maker() as session, session.begin():
                result = await imap_sync.imap_sync_service.sync_connection(
                    session, connection_id=world.mailbox, folders=("Archive",)
                )
                assert result["total_created"] == expected and result["folders"][0]["last_uid"] == 7
    assert world.calls == ["refresh", "XOAUTH2", "fetch", "closed", "XOAUTH2", "closed"]


@pytest.mark.parametrize("user,tenant,folder", [(1, 0, "Archive"), (0, 1, "Archive"), (0, 0, "Other")])
async def test_incremental_sync_cannot_override_account_or_folder(world, user, tenant, folder):
    with actor(world, user=user, tenant=tenant):
        async with async_session_maker() as session, session.begin():
            with pytest.raises(imap_sync.ImapSyncError, match="^connection_unavailable$"):
                await imap_sync.imap_sync_service.sync_connection(
                    session, connection_id=world.mailbox, folders=(folder,)
                )
            if user or tenant:
                with pytest.raises(imap_sync.ImapSyncError, match="^connection_unavailable$"):
                    await imap_sync.configure_imap_folders(session, connection_id=world.mailbox, folders=["Other"])
    assert not world.calls


@pytest.mark.parametrize("failure", ["imap", "checkpoint"])
async def test_successful_rotation_survives_rollback_and_restart(world, monkeypatch, failure, caplog):
    first = await admit(world)
    with monkeypatch.context() as patch:
        if failure == "imap":
            patch.setattr(world, "reject_imap", True)
        else:
            patch.setattr(task_run_worker, "MAX_CHECKPOINT_BYTES", 1)
        assert await dispatch(first) == "failed"
    assert world.calls == ["refresh", "XOAUTH2", "fetch", "closed"]
    with actor(world):
        async with async_session_maker() as session:
            row = await session.get(WorkspaceConnectionSecret, world.mailbox)
            bundle = decode_secret_bundle(row.secret_encrypted)
            assert (bundle["access_token"], bundle["refresh_token"]) == (TOKEN, ROTATED)
            run = await session.get(TaskRun, first.run_id)
            assert run.result["code"] == ("reauth_required" if failure == "imap" else "task_checkpoint_limit")
            assert all(value not in repr(run.result) + caplog.text for value in (TOKEN, REFRESH, ROTATED))
            assert (
                await session.scalar(select(UnifiedMessage.id).where(UnifiedMessage.connection_id == world.mailbox))
                is None
            )
        second = await task_run_service.admit_manual(
            first.task_id, expected_revision=first.revision, request_key="retry-after-failure"
        )
    assert await dispatch(second) == "done"
    assert world.calls == ["refresh", "XOAUTH2", "fetch", "closed", "XOAUTH2", "fetch", "closed"]


async def test_competing_readers_recheck_the_committed_secret_under_lock(world):
    from app.models.managers.workspace_connection_manager import _authorize

    ready = asyncio.Barrier(2)

    async def read():
        with actor(world):
            async with async_session_maker() as session, session.begin():
                await _authorize(session, world.tenants[0].id, world.users[0].id, require_source_view=True)
                conn = await session.get(WorkspaceConnection, world.mailbox, with_for_update={"read": True})
                assert conn.owner_user_id == world.users[0].id and conn.state == "verified"
                previous = await session.get(WorkspaceConnectionSecret, world.mailbox)
                assert decode_secret_bundle(previous.secret_encrypted)["refresh_token"] == REFRESH
                await ready.wait()
                assert await imap_sync.header_access_token(session, conn) == TOKEN
                current = await session.get(WorkspaceConnectionSecret, world.mailbox)
                assert decode_secret_bundle(current.secret_encrypted)["refresh_token"] == ROTATED

    async with asyncio.timeout(20), asyncio.TaskGroup() as group:
        group.create_task(read())
        group.create_task(read())
    assert world.calls == ["refresh"]


@pytest.mark.parametrize("requested,cap", [(None, 2), (1000, 2), (1, 1)])
async def test_incremental_limit_and_oversized_header_keep_last_safe_cursor(world, monkeypatch, requested, cap):
    assert imap_sync.MAX_OAUTH_HEADERS_PER_FOLDER == 100
    monkeypatch.setattr(imap_sync, "MAX_OAUTH_HEADERS_PER_FOLDER", 2)
    world.uids = list(range(1, cap + 2))

    async def sync():
        async with async_session_maker() as session, session.begin():
            summary = await imap_sync.imap_sync_service.sync_connection(
                session, connection_id=world.mailbox, folders=("Archive",), max_messages_per_folder=requested
            )
            return summary["folders"][0]

    with actor(world):
        first = await sync()
        assert first["batch_incomplete"] and (first["last_uid"], first["created"]) == (cap, cap)
        world.oversized = True
        with pytest.raises(imap_sync.ImapSyncError, match="^invalid_header_response$"):
            await sync()
        async with async_session_maker() as session:
            conn = await session.get(WorkspaceConnection, world.mailbox)
            assert conn.config["imap_sync_state"]["Archive"]["last_uid"] == cap
        world.oversized = False
        final = await sync()
        assert not final["batch_incomplete"] and (final["last_uid"], final["created"]) == (cap + 1, 1)
        assert (await sync())["created"] == 0
        assert world.calls.count("refresh") == 1 and world.calls.count("fetch") == 3
