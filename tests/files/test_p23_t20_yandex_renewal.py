"""Synthetic encrypted grants, serialized in-memory transactions and mock HTTP only."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.catalog import CATALOG_VERSION
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models import (
    ConnectorProvider,
    FileCatalogObject,
    Tenant,
    TenantUser,
    User,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
    WorkspaceRole,
)
from app.models.managers import file_catalog_manager
from app.models.managers import yandex_disk_grant as grants
from app.models.managers.file_content_manager import FileContentManager
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace import yandex_reader
from app.utils.crypto import decrypt_secret, encrypt_secret

ARGS = dict(tenant_id=1, actor_id=2, connection_id=3)
PAYLOAD = dict(access_token="old-access", refresh_token="old-refresh", expires_in=400)
NEW = dict(access_token="new-access", refresh_token="new-refresh", expires_in=400)


class Store:
    """Only a successful transaction publishes changes to the next reader."""

    def __init__(self):
        self.now = 1000
        self.lock = asyncio.Lock()
        self.connection = SimpleNamespace(
            id=3,
            provider_id="yandex_disk",
            platform="yandex_disk",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            account_key="mount",
            config={"file_policy": {"version": 1, "root": "disk:/work", "restrictions": []}},
            state="verified",
            is_active=True,
        )
        self.calls = []
        self.requests = []
        self.status = 200
        self.reply = NEW
        self.member = SimpleNamespace(role_id=1)

    @asynccontextmanager
    async def session(self):
        yield self

    @asynccontextmanager
    async def begin(self):
        async with self.lock:
            self.row = deepcopy(self.connection)
            self.secret = SimpleNamespace(secret_encrypted=self.cipher)
            yield
            self.connection, self.cipher = self.row, self.secret.secret_encrypted

    async def execute(self, statement):
        assert self.lock.locked() and statement._for_update_arg is not None
        entity = statement.column_descriptions[0]["entity"]
        if entity is WorkspaceConnection:
            assert not statement._for_update_arg.read
            params = statement.compile().params.values()
            assert all(key in params for key in (1, 2, 3))
        item = {User: 2, Tenant: 1, TenantUser: self.member, WorkspaceRole: "manager", WorkspaceConnection: self.row}[
            entity
        ]
        return SimpleNamespace(scalar_one_or_none=lambda: item)

    async def scalars(self, statement):
        assert self.lock.locked()
        assert statement.column_descriptions[0]["entity"] is ConnectorProvider
        assert ARGS["actor_id"] in statement.compile().params.values()
        return ["yandex_disk"]

    async def get(self, model, key):
        assert self.lock.locked() and model is WorkspaceConnectionSecret and key == 3
        return self.secret

    async def scalar(self, statement):
        assert self.lock.locked()
        entity = statement.column_descriptions[0]["entity"]
        if entity is WorkspaceConnectionSecret:
            return 3 if self.cipher else None
        assert entity is FileCatalogObject
        return SimpleNamespace(name="a.txt", path="disk:/work/a.txt", observation_number=1)

    async def rotate(self, *, refresh_token, client_id, client_secret):
        assert not self.lock.locked()
        assert (client_id, client_secret) == ("client", "client-secret")
        pending = decrypt_secret(self.cipher)
        assert "pending" in pending and refresh_token not in pending and "old-access" not in pending
        self.calls.append(refresh_token)
        if isinstance(self.reply, BaseException):
            raise self.reply
        if callable(self.reply):
            return await self.reply()
        return self.reply

    async def read(self, **kw):
        def handler(request):
            assert self.lock.locked() and request.url.params["path"] == "disk:/work"
            self.requests.append(request.headers["authorization"])
            return httpx.Response(
                self.status, json={"path": "disk:/work", "type": "dir", "_embedded": {"items": [], "offset": 0}}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await yandex_reader.list_owned_folder(**{**ARGS, **kw}, client=client)


@pytest.fixture
def store(monkeypatch):
    db = Store()
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "client")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("client-secret"))
    monkeypatch.setattr(grants, "time", lambda: db.now)
    monkeypatch.setattr(grants, "refresh_yandex_token", db.rotate)
    monkeypatch.setattr(yandex_reader, "async_session_maker", db.session)
    monkeypatch.setattr(file_catalog_manager, "async_session_maker", db.session)
    db.cipher = encrypt_secret(grants.make_grant(PAYLOAD, "client"))
    db.now += 300
    with tenant_scope(1), permission_scope(SimpleNamespace(id=2, is_active=True)):
        yield db


@pytest.mark.parametrize(
    "bad",
    [
        {"access_token": "bad token"},
        {"refresh_token": ""},
        {"scope": "cloud_api:disk.read cloud_api:disk.write"},
        {"scope": None},
        {"expires_in": 0},
        {"expires_in": True},
        {"expires_in": "3600"},
    ],
)
def test_invalid_grant_never_exposes_tokens(bad):
    with pytest.raises(MetadataError) as exc:
        grants.make_grant({**PAYLOAD, **bad}, "client")
    assert str(exc.value) in {"unexpected_scope", "invalid_credentials"}
    assert "old-" not in repr(exc.value)


async def test_legacy_and_no_refresh_until_expiry(store):
    for token in ("manual", grants.make_grant({"access_token": "legacy"}, "client")):
        store.cipher = encrypt_secret(token)
        await store.read()
    plain = grants.make_grant(dict(access_token="limited", expires_in=10), "client")
    store.cipher = encrypt_secret(plain)
    store.now += 9
    await store.read()
    store.now += 1
    with pytest.raises(MetadataError, match="reauthorization_required"):
        await store.read()
    assert store.connection.state == "reauth" and not store.cipher
    assert store.calls == [] and store.requests == ["OAuth manual", "OAuth legacy", "OAuth limited"]


async def test_renewal_commits_before_list_and_uses_new_refresh_even_if_access_unchanged(store):
    store.reply = {**NEW, "access_token": "old-access"}
    store.status = 503
    with pytest.raises(MetadataError, match="provider_unavailable"):
        await store.read()
    assert "new-refresh" in decrypt_secret(store.cipher) and "new-refresh" not in store.cipher
    store.status = 200
    await store.read()
    assert store.calls == ["old-refresh"]
    store.now += 300
    store.reply = NEW
    await store.read()
    assert store.calls == ["old-refresh", "new-refresh"]
    assert store.requests == ["OAuth old-access", "OAuth old-access", "OAuth new-access"]


async def test_long_lived_grant_renews_on_first_read_after_90_days(store):
    store.cipher = encrypt_secret(grants.make_grant({**PAYLOAD, "expires_in": 365 * 86400}, "client"))
    store.now += 90 * 86400 - 1
    await store.read()
    assert not store.calls
    store.now += 1
    await store.read()
    assert store.calls == ["old-refresh"] and store.requests == ["OAuth old-access", "OAuth new-access"]


async def test_concurrent_reader_observes_committed_pending_then_new_access(store):
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_other_read():
        entered.set()
        await release.wait()
        return NEW

    store.reply = wait_for_other_read
    async with asyncio.timeout(3):
        first = asyncio.create_task(store.read())
        await entered.wait()
        with pytest.raises(MetadataError, match="provider_unavailable"):
            await store.read()
        release.set()
        await first
        await store.read()
    assert store.calls == ["old-refresh"] and store.requests == ["OAuth new-access"] * 2


@pytest.mark.parametrize("change", ["disabled", "replaced", "membership", "root", "task"])
async def test_rechecks_entire_authorization_after_refresh(store, change):
    checks = []

    async def task_guard(session, connection):
        assert session is store and connection.id == 3 and store.lock.locked()
        if checks and change == "task":
            raise ConnectionDenied()
        checks.append(True)

    async def revoke():
        assert checks
        if change == "disabled":
            store.connection.is_active = False
            store.cipher = ""
        if change == "replaced":
            store.cipher = encrypt_secret("replacement")
        if change == "membership":
            store.member = None
        if change == "root":
            store.connection.config["file_policy"]["root"] = "disk:/other"
        return NEW

    store.reply = revoke
    with pytest.raises(ConnectionDenied):
        await store.read(before_read=task_guard)
    assert store.calls == ["old-refresh"] and store.requests == []
    if change == "disabled":
        assert store.cipher == ""
    elif change == "replaced":
        assert decrypt_secret(store.cipher) == "replacement"
    else:
        assert "pending" in decrypt_secret(store.cipher)


async def test_denied_task_or_actor_or_folder_never_rotates(store):
    async def denied(session, connection):
        assert session is store and connection.id == 3
        raise ConnectionDenied()

    for kw in [dict(actor_id=4), dict(tenant_id=5), dict(folder="disk:/private"), dict(before_read=denied)]:
        with pytest.raises(ConnectionDenied):
            await store.read(**kw)
    assert not store.requests and not store.calls


@pytest.mark.parametrize(
    "reply",
    [
        MetadataError("reauthorization_required"),
        MetadataError("provider_unavailable"),
        {**NEW, "scope": "cloud_api:disk.write"},
        {"access_token": "no-lifetime"},
        {**NEW, "expires_in": False},
    ],
)
async def test_lost_rotation_never_replays_or_discloses(store, reply, caplog):
    store.reply = reply
    with pytest.raises(MetadataError) as exc:
        await store.read()
    assert str(exc.value) == (
        "provider_unavailable" if str(reply) == "provider_unavailable" else "reauthorization_required"
    )
    assert store.connection.state == "reauth" and not store.cipher
    with pytest.raises(ConnectionDenied):
        await store.read()
    assert store.calls == ["old-refresh"] and not store.requests
    assert all(value not in str(exc.value) + caplog.text for value in ["client-secret", "old-refresh", "new-access"])


async def test_cancelled_rotation_expires_pending_without_replay(store):
    store.reply = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await store.read()
    store.now += 61
    with pytest.raises(MetadataError, match="reauthorization_required"):
        await store.read()
    assert store.calls == ["old-refresh"] and not store.requests and store.connection.state == "reauth"


async def test_bounded_content_pins_rotated_credential_and_rechecks_after_download(store):
    manager = FileContentManager(enabled=True)
    access = await manager.authorize(**ARGS, object_id=7)
    assert access.token == "new-access" and "new-access" not in repr(access)
    assert await manager.authorize(**ARGS, object_id=7, previous=access) == access
    store.cipher = encrypt_secret("different")
    with pytest.raises(ConnectionDenied):
        await manager.authorize(**ARGS, object_id=7, previous=access)
    assert store.calls == ["old-refresh"]


async def test_download_expiry_denies_result_but_preserves_refresh_for_next_read(store):
    manager = FileContentManager(enabled=True)
    store.cipher = encrypt_secret(grants.make_grant({**PAYLOAD, "expires_in": 4}, "client"))
    original = store.cipher
    access = await manager.authorize(**ARGS, object_id=7)
    assert access.token == "old-access"
    store.now += 4
    with pytest.raises(ConnectionDenied):
        await manager.authorize(**ARGS, object_id=7, previous=access)
    assert not store.calls and store.cipher == original and store.connection.state == "verified"
    renewed = await manager.authorize(**ARGS, object_id=7)
    assert renewed.token == "new-access" and store.calls == ["old-refresh"]
    assert await manager.authorize(**ARGS, object_id=7, previous=renewed) == renewed
