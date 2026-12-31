"""T33: canonical Yandex mailbox collection. Transport is synthetic on every path.

Run the source-only subset with -k 'not pg16' --noconftest. The pg16 case
requires the project's redirected, isolated DB and the normal root conftest.
"""

import json
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.core import database
from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION, PROVIDERS
from app.integrations.email import imap_sync as imap
from app.integrations.oauth.service import encode_secret_bundle
from app.models import Tenant, TenantUser, User, WorkspaceConnection, WorkspaceConnectionSecret, WorkspaceRole
from app.services.connections import provider_oauth as oauth
from app.utils.crypto import encrypt_secret

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.asyncio, pytest.mark.tenancy]

LOGIN = "inbox@fixture.invalid"
ACCESS = "synthetic-mail-access-only"
REFRESH = "synthetic-mail-refresh-only"
FOLDER = "Research"


def mailbox(method="oauth2"):
    return WorkspaceConnection(
        tenant_id=13,
        owner_user_id=19,
        provider_id="yandex_mail",
        platform=PROVIDERS["yandex_mail"].platform,
        schema_version=CATALOG_VERSION,
        auth_method=method,
        account_key=LOGIN,
        label="Test mailbox",
        config={"account_login": LOGIN, "imap_folders": [FOLDER]},
        state="verified",
        check_code="imap_authenticated",
        is_active=True,
    )


def token(expired=False):
    return encode_secret_bundle(
        access_token="synthetic-expired-token" if expired else ACCESS,
        refresh_token=REFRESH,
        expires_at=datetime.now(UTC) + timedelta(hours=-1 if expired else 1),
        scope=oauth.YANDEX_MAIL_SCOPE,
        client_id="t33-test-mail-client",
    )


@pytest.fixture
def wire(monkeypatch):
    """Replace DNS/TLS/HTTP only. Never issue a request, including on failure paths."""
    calls = []
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    for kind in ("AUTH", "DISK", "DISK_WRITE", "CALENDAR"):
        monkeypatch.setattr(settings, f"YANDEX_{kind}_CLIENT_ID", f"t33-test-{kind.lower()}")
    monkeypatch.setattr(settings, "YANDEX_MAIL_CLIENT_ID", "t33-test-mail-client")
    monkeypatch.setattr(settings, "YANDEX_MAIL_CLIENT_SECRET", SecretStr("t33-test-only"))
    monkeypatch.setattr(oauth, "post_oauth_form", AsyncMock(side_effect=AssertionError("unexpected token exchange")))

    def target(host, port, *, policy):
        assert host == "imap.yandex.ru" and port == 993
        return SimpleNamespace(host=host, addresses=["192.0.2.1"])

    class Client:
        untagged_responses = {"UIDVALIDITY": [b"501"]}

        def __init__(self, host, address):
            assert host == "imap.yandex.ru" and address == "192.0.2.1"
            calls.append("open")

        def authenticate(self, mechanism, respond):
            assert mechanism == "XOAUTH2"
            assert respond(b"") == f"user={LOGIN}\x01auth=Bearer {ACCESS}\x01\x01".encode()
            calls.append("oauth")
            return "OK", [b"authenticated"]

        def login(self, name, value):
            assert name == LOGIN and value == "synthetic-app-password"
            calls.append("password")

        def select(self, folder, *, readonly):
            assert folder.strip('"') == FOLDER and readonly is True
            calls.append("select")
            return "OK", [b"1"]

        def uid(self, command, *args):
            if command == "SEARCH":
                assert args[0] is None
                return "OK", [b"7"]
            assert command == "FETCH" and args[0] == "7"
            spec = args[1].upper()
            assert "BODY.PEEK[HEADER.FIELDS (" in spec and spec.count("BODY") == 1
            assert "RFC822" not in spec and "BODYSTRUCTURE" not in spec
            calls.append("fetch")
            header = b"From: sender@example.invalid\r\nTo: inbox@fixture.invalid\r\nSubject: T33 fixture\r\nMessage-ID: <t33@example.invalid>\r\n\r\n"
            return "OK", [(b"1 (UID 7 FLAGS ())", header)]

        def shutdown(self):
            calls.append("close")

    monkeypatch.setattr(imap, "acquire_outbound_target", target)
    monkeypatch.setattr(imap, "_PinnedIMAP", Client)
    return calls


class OneMailbox:
    """Minimal persistence boundary. Cursor survives separate sync service instances."""

    def __init__(self, row, ciphertext):
        self.row = row
        self.secret = WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=ciphertext)
        self.flush = AsyncMock()

    @contextmanager
    def scope(self, monkeypatch):
        actor = User(id=self.row.owner_user_id, is_active=True)
        monkeypatch.setattr(database, "async_session_maker", self.renewal)
        with tenant_scope(self.row.tenant_id), permission_scope(actor, is_owner=True):
            yield

    async def execute(self, query):
        entity = query.column_descriptions[0]["entity"]
        if entity is imap.UnifiedMessage:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
        params = query.compile().params
        if entity is TenantUser:
            assert (params["tenant_id_1"], params["user_id_1"], params["channel_1"]) == (
                self.row.tenant_id,
                self.row.owner_user_id,
                "web",
            )
            row = TenantUser(
                tenant_id=self.row.tenant_id, user_id=self.row.owner_user_id, channel="web", is_active=True, role_id=3
            )
        elif entity in (User, Tenant, WorkspaceRole):
            key = {User: self.row.owner_user_id, Tenant: self.row.tenant_id, WorkspaceRole: 3}[entity]
            assert params["id_1"] == key
            row = "owner" if entity is WorkspaceRole else key
        else:
            assert entity in (WorkspaceConnection, WorkspaceConnectionSecret)
            row = self.row if entity is WorkspaceConnection else self.secret
        return SimpleNamespace(scalar_one_or_none=lambda: row)

    @asynccontextmanager
    async def renewal(self):
        # Renewal locks the latest secret in a separate short transaction.
        pending = WorkspaceConnectionSecret(connection_id=self.row.id, secret_encrypted=self.secret.secret_encrypted)
        locked = False

        async def get(model, key, **kwargs):
            nonlocal locked
            assert model is WorkspaceConnectionSecret and key == self.row.id
            if not locked:
                assert kwargs == {"with_for_update": True, "populate_existing": True}
                locked = True
            return pending

        @asynccontextmanager
        async def begin():
            yield
            assert locked
            self.secret.secret_encrypted = pending.secret_encrypted

        yield SimpleNamespace(get=get, begin=begin)

    def expire(self, secret):
        # The in-memory row already reflects the independent commit.
        assert secret is self.secret

    async def get(self, model, key):
        assert model is WorkspaceConnectionSecret and key == self.row.id
        return self.secret


@pytest.mark.parametrize("method,login_event", [("app_password", "password"), ("oauth2", "oauth")])
async def test_header_sync_restarts_without_reingesting_same_uid(wire, monkeypatch, method, login_event):
    row = mailbox(method)
    row.id = 29
    db = OneMailbox(row, token() if method == "oauth2" else encrypt_secret("synthetic-app-password"))
    persist = AsyncMock(return_value=SimpleNamespace(created=True, uid_rebound=False))
    monkeypatch.setattr(imap, "ingest", persist)
    with db.scope(monkeypatch):
        first = await imap.ImapSyncService().sync_connection(db, connection_id=row.id, folders=(FOLDER,))
        restarted = await imap.ImapSyncService().sync_connection(db, connection_id=row.id, folders=(FOLDER,))
    assert (first["total_created"], restarted["total_created"]) == (1, 0)
    persist.assert_awaited_once()
    stored = persist.await_args.args[1]
    assert (stored.connection_id, stored.original_id, stored.subject) == (29, "Research:501:7", "T33 fixture")
    assert wire == ["open", login_event, "select", "fetch", "close", "open", login_event, "select", "close"]


@pytest.mark.parametrize("provider", ["gmail", "custom_mail"])
async def test_unsupported_oauth_mail_stays_off_imap(wire, provider, monkeypatch):
    row = mailbox()
    row.id, row.provider_id, row.platform = 29, provider, PROVIDERS[provider].platform
    db = OneMailbox(row, token())
    with db.scope(monkeypatch), pytest.raises(imap.ImapSyncError):
        await imap.ImapSyncService().sync_connection(db, connection_id=row.id, folders=(FOLDER,))
    assert not wire
    oauth.post_oauth_form.assert_not_awaited()


async def test_expired_grant_rotates_once_and_reuses_new_token(wire, monkeypatch):
    row = mailbox()
    row.id = 29
    db = OneMailbox(row, token(expired=True))
    fresh = AsyncMock(
        return_value=(200, {"access_token": ACCESS, "expires_in": 3600, "scope": oauth.YANDEX_MAIL_SCOPE})
    )
    monkeypatch.setattr(oauth, "post_oauth_form", fresh)
    persist = AsyncMock(return_value=SimpleNamespace(created=True, uid_rebound=False))
    monkeypatch.setattr(imap, "ingest", persist)
    with db.scope(monkeypatch):
        for _ in range(2):
            await imap.ImapSyncService().sync_connection(db, connection_id=row.id, folders=(FOLDER,))
    fresh.assert_awaited_once()
    assert fresh.await_args.args[0] == oauth.SPECS["yandex_mail"].token_url
    assert fresh.await_args.kwargs["data"]["client_id"] == "t33-test-mail-client"
    assert wire.count("oauth") == 2 and wire.count("fetch") == 1
    persist.assert_awaited_once()


async def test_denied_refresh_stops_before_mail_transport(wire, monkeypatch, caplog):
    row = mailbox()
    row.id = 29
    db = OneMailbox(row, token(expired=True))
    denied = AsyncMock(return_value=(400, {"error": "invalid_grant"}))
    monkeypatch.setattr(oauth, "post_oauth_form", denied)
    with db.scope(monkeypatch), pytest.raises(imap.ImapSyncError) as failure:
        await imap.ImapSyncService().sync_connection(db, connection_id=row.id, folders=(FOLDER,))
    denied.assert_awaited_once()
    assert denied.await_args.args[0] == oauth.SPECS["yandex_mail"].token_url
    assert denied.await_args.kwargs["data"]["refresh_token"] == REFRESH
    assert row.state == "reauth" and not wire
    assert all(value not in str(failure.value) + caplog.text for value in (ACCESS, REFRESH))


async def test_pg16_discover_publish_execute_replay_then_disconnect(workspace, wire):
    from app.core.database import async_session_maker
    from app.integrations.task_resource_pins import WorkspaceAccountPin
    from app.integrations.task_resources import validate_operation_selection
    from app.jobs.dispatcher import _execute_claimed
    from app.models.managers.job_manager import JobManager
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from app.services.task_execution_plans import execution_plan_service
    from app.services.task_run_admission import task_run_service
    from app.services.task_source_eligibility import eligible_sources
    from tests.shared.execution_plan_payloads import mail_plan
    from tests.support.schema_guard import require_isolated_schema

    require_isolated_schema()
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            row = mailbox()
            row.tenant_id, row.owner_user_id = workspace.tenants[0].id, workspace.user.id
            db.add(row)
            await db.flush()
            conn_id = row.id
            db.add(WorkspaceConnectionSecret(connection_id=conn_id, secret_encrypted=token()))
            other = mailbox()
            other.tenant_id, other.owner_user_id = row.tenant_id, workspace.other_user.id
            db.add(other)
            await db.flush()
            other_id, other_pin = other.id, WorkspaceAccountPin.from_connection(other)
            db.add(WorkspaceConnectionSecret(connection_id=other_id, secret_encrypted=token()))
        available = (await eligible_sources("mail"))["sources"]
        assert all(item["binding"]["resource_id"] != other_id for item in available)
        choices = [item["binding"] for item in available if item["binding"]["resource_id"] == conn_id]
        assert [item["path"] for item in choices] == [FOLDER]
        binding = choices[0]
        async with async_session_maker() as db:
            other_binding = {
                **binding,
                "resource_id": other_id,
                "credential_pin": {**binding["credential_pin"], "digest": other_pin.digest},
            }
            denied = await validate_operation_selection(
                db,
                tenant_id=workspace.tenants[0].id,
                actor_id=workspace.user.id,
                operation="mail.read_headers",
                binding=other_binding,
            )
            assert not denied.runnable and not denied.selected
        payload = mail_plan(conn_id, binding["credential_pin"]["digest"])
        payload["steps"] = payload["steps"][:2]
        payload["bindings"] = [{"name": "inbox", **binding}]
        task = await task_service.create(CreateTask(title="T33 synthetic header collection"))
        ref = await execution_plan_service.publish(task.id, task.version, json.dumps(payload), require_runnable=True)
        receipt = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="t33-read")
    with workspace.scope(1):
        assert all(item["binding"]["resource_id"] != conn_id for item in (await eligible_sources("mail"))["sources"])
    job = await JobManager.claim_job(receipt.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "done"
    assert wire == ["open", "oauth", "select", "fetch", "close"]
    with workspace.scope():
        visible = await task_run_service.get_receipt(receipt.run_id)
        assert visible.result["steps"]["read"] == {"status": "done", "count": 1}
        replay = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="t33-read")
        assert (replay.run_id, replay.job_id) == (receipt.run_id, receipt.job_id)
        next_run = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="t33-again")
        async with async_session_maker() as db, db.begin():
            row = await db.get(WorkspaceConnection, conn_id)
            row.state, row.is_active = "disabled", False
    wire.clear()
    job = await JobManager.claim_job(next_run.job_id)
    assert job is not None and (await _execute_claimed(job))["status"] == "failed"
    assert not wire
