"""Source-only Yandex picker and credential rotation regressions."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.core.config import settings
from app.integrations.catalog import CATALOG_VERSION
from app.models import WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers import yandex_disk_grant as grants
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace import folder_permissions, yandex_picker
from app.services.file_workspace.connections import FolderConnectionInputError
from app.services.file_workspace.disk_create import _write_root
from app.utils.crypto import decrypt_secret, encrypt_secret

__source_only__ = True

_OWNER = {"tenant_id": 23, "actor_id": 41}
_GROUP = "file-conn:" + "1" * 32
_OTHER = "file-conn:" + "2" * 32


@pytest.fixture
def picker(monkeypatch):
    clock = SimpleNamespace(now=10_000)
    rows, secrets, requests = {}, {}, []
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "synthetic-read-app")
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_ID", "synthetic-write-app")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("synthetic-read-secret"))
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr("synthetic-write-secret"))
    monkeypatch.setattr(grants, "time", lambda: clock.now)

    def add_donor(*, group=_GROUP, root="/Reports", write=False, manual=False):
        row = WorkspaceConnection(
            id=len(rows) + 1,
            tenant_id=_OWNER["tenant_id"],
            owner_user_id=_OWNER["actor_id"],
            platform="yandex_disk",
            provider_id="yandex_disk",
            auth_method="oauth_token",
            schema_version=CATALOG_VERSION,
            label="Synthetic Disk",
            account_key=group,
            config={
                "file_policy": {
                    "root": root,
                    "version": 1,
                    "restrictions": [],
                    **({"write_consent": True} if write else {}),
                }
            },
            is_active=True,
            state="verified",
        )
        rows[row.id] = row
        plaintext = (
            "synthetic-manual-token"
            if manual
            else grants.make_grant(
                {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": 40},
                grants.disk_client(write)[0],
                write=write,
            )
        )
        secrets[row.id] = WorkspaceConnectionSecret(connection_id=row.id, secret_encrypted=encrypt_secret(plaintext))
        return row

    class Session:
        waited_for_donor = False

        @asynccontextmanager
        async def begin(self):
            yield

        async def execute(self, query):
            assert query.column_descriptions[0]["entity"] is WorkspaceConnection
            assert "workspace_connection_secrets" in str(query)
            return SimpleNamespace(all=lambda: [(row, secrets.get(row.id)) for row in rows.values() if row.is_active])

        async def scalars(self, query):
            if query.column_descriptions[0]["entity"] is WorkspaceConnectionSecret:
                assert "FOR UPDATE" in str(query)
                (ids,) = query.compile().params.values()
                return [secret for key, secret in secrets.items() if key in ids]
            assert "FOR UPDATE" in str(query)
            active = [row for row in rows.values() if row.is_active]
            if "LIKE" in str(query) and not self.waited_for_donor:
                # First group-lock snapshot cannot yet see the concurrent picker addition.
                self.waited_for_donor = True
                active = active[:1]
            return SimpleNamespace(all=lambda: active)

        async def get(self, model, key):
            assert model is WorkspaceConnectionSecret
            return secrets.get(key)

        def add(self, item):
            if isinstance(item, WorkspaceConnection):
                item.id = len(rows) + 1
                rows[item.id] = item
            else:
                assert isinstance(item, WorkspaceConnectionSecret)
                secrets[item.connection_id] = item

        async def flush(self):
            pass

    @asynccontextmanager
    async def session():
        yield Session()

    async def connection(_, tenant_id, actor_id, connection_id):
        assert (tenant_id, actor_id) == tuple(_OWNER.values())
        return rows[connection_id]

    def disk_response(request):
        assert request.method == "GET" and request.url.host == "cloud-api.yandex.net"
        target = request.url.params["path"]
        requests.append((target, request.headers["authorization"]))
        return httpx.Response(
            200,
            json={
                "type": "dir",
                "path": target,
                "_embedded": {
                    "offset": int(request.url.params.get("offset", "0")),
                    "items": (
                        [
                            {"type": "dir", "path": "disk:/Reports", "name": "Reports"},
                            {"type": "dir", "path": "disk:/Projects", "name": "Projects"},
                            {"type": "file", "path": "disk:/report.txt", "name": "report.txt"},
                        ]
                        if target == "disk:/"
                        else []
                    ),
                },
            },
        )

    class MetadataClient:
        @asynccontextmanager
        async def stream(self, *args, **kwargs):
            async with httpx.AsyncClient(transport=httpx.MockTransport(disk_response)) as client:
                async with client.stream(*args, **kwargs) as response:
                    yield response

    auth = AsyncMock()
    allowed = AsyncMock(return_value=True)
    for module in (yandex_picker, folder_permissions):
        monkeypatch.setattr(module, "async_session_maker", session)
        monkeypatch.setattr(module, "_authorize", auth)
        monkeypatch.setattr(module, "_connection", connection)
    monkeypatch.setattr(yandex_picker, "YandexMetadataClient", MetadataClient)
    monkeypatch.setattr(yandex_picker, "provider_allowed", allowed)
    return SimpleNamespace(
        add=add_donor, rows=rows, secrets=secrets, clock=clock, requests=requests, auth=auth, allowed=allowed
    )


async def _open():
    (source,) = await yandex_picker.yandex_picker_sources(**_OWNER)
    return {**_OWNER, "connection_id": source["id"], "revision": source["revision"]}


@pytest.mark.asyncio
async def test_picker_uses_one_verified_oauth_grant_and_blocks_manual_stale_and_overlapping_mounts(picker):
    donor = picker.add()
    manual = picker.add(group=_OTHER, root="/Manual", manual=True)
    action = await _open()
    assert action["connection_id"] == donor.id and picker.requests == []
    with pytest.raises(ConnectionDenied):
        await yandex_picker.browse_yandex_picker(**{**action, "connection_id": manual.id})
    with pytest.raises(folder_permissions.FolderPolicyConflict):
        await yandex_picker.browse_yandex_picker(**{**action, "revision": "previous"})
    picker.allowed.return_value = False
    with pytest.raises(ConnectionDenied):
        await yandex_picker.browse_yandex_picker(**action)
    picker.allowed.return_value = True
    assert picker.requests == []

    page = await yandex_picker.browse_yandex_picker(**action)
    assert [item.name for item in page.items] == ["Reports", "Projects"]
    (mounted,) = await yandex_picker.save_yandex_picker(**action, folders=[("/Projects", "list")])
    assert picker.secrets[mounted["id"]].secret_encrypted == picker.secrets[donor.id].secret_encrypted
    assert folder_permissions.policy_view(picker.rows[mounted["id"]])["root_access"] == "list"
    assert await _open() == action
    before = list(picker.requests)
    with pytest.raises(FolderConnectionInputError, match="overlapping_folders"):
        await yandex_picker.save_yandex_picker(**action, folders=[("/Projects/Subfolder", "read")])
    assert picker.requests == before
    picker.auth.assert_awaited_with(
        ANY,
        _OWNER["tenant_id"],
        _OWNER["actor_id"],
        write=True,
        require_source_view=True,
    )


@pytest.mark.asyncio
async def test_picker_write_donor_rotates_all_readonly_mounts_without_granting_writes(picker, monkeypatch):
    donor = picker.add(write=True)
    action = await _open()
    with pytest.raises(FolderConnectionInputError, match="missing_write_consent"):
        await yandex_picker.save_yandex_picker(**action, folders=[("/Projects", "read_write")])
    (mounted,) = await yandex_picker.save_yandex_picker(**action, folders=[("/Projects", "read")])
    child = picker.rows[mounted["id"]]
    assert folder_permissions.policy_view(child)["root_access"] == "read"
    with pytest.raises(ConnectionDenied):
        _write_root(child)
    assert _write_root(donor)[1] == "disk:/Reports"

    refresh = AsyncMock(
        return_value={
            "access_token": "renewed-synthetic-access",
            "refresh_token": "renewed-synthetic-refresh",
            "expires_in": 100,
        }
    )
    monkeypatch.setattr(grants, "refresh_yandex_token", refresh)
    picker.clock.now += 31
    await yandex_picker.browse_yandex_picker(**action)
    refresh.assert_awaited_once_with(
        refresh_token="synthetic-refresh", client_id="synthetic-write-app", client_secret="synthetic-write-secret"
    )
    assert picker.requests[-1] == ("disk:/", "OAuth renewed-synthetic-access")
    assert picker.secrets[child.id].secret_encrypted == picker.secrets[donor.id].secret_encrypted
    assert grants.write_granted(decrypt_secret(picker.secrets[child.id].secret_encrypted))

    view = folder_permissions.policy_view(child)
    pending = await folder_permissions.set_root_access(
        **_OWNER,
        connection_id=child.id,
        binding="synthetic-browser",
        expected_revision=view["revision"],
        access="read_write",
    )
    assert pending.from_write_picker and pending.choices == (("disk:/Projects", "read_write"),)
    with pytest.raises(ConnectionDenied):
        _write_root(child)


@pytest.mark.asyncio
async def test_picker_keeps_independent_grants_in_the_same_setup_only(picker):
    read = picker.add(group=_GROUP + ":0")
    write = picker.add(group=_GROUP + ":1", root="/Work", write=True)
    sibling = picker.add(group=_GROUP + ":2", root="/Other")
    picker.secrets[sibling.id].secret_encrypted = picker.secrets[read.id].secret_encrypted
    separate = picker.add(group=_OTHER, root="/Different")
    first, second = await yandex_picker.yandex_picker_sources(**_OWNER)
    assert first["id"] == read.id and second["id"] == separate.id and second["alternatives"] == []
    (alternate,) = first["alternatives"]
    assert set(alternate) == {"id", "revision"} and alternate["id"] == write.id
    assert {mount["id"] for mount in first["mounts"]} == {read.id, write.id, sibling.id}
    assert {mount["id"] for mount in second["mounts"]} == {separate.id}
    assert next(mount for mount in first["mounts"] if mount["id"] == write.id)["access"] == "read_write"
    assert picker.requests == []
