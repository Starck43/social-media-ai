"""Real PostgreSQL row locks, rollback and per-grant rotation. Synthetic provider boundaries."""

import asyncio

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models import ActionAuditEvent, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers import yandex_disk_grant as grants
from app.models.managers.workspace_connection_manager import ConnectionDenied, WorkspaceConnectionManager
from app.services.file_workspace import folder_permissions as permissions
from app.services.file_workspace.connections import create_yandex_connections
from app.services.file_workspace.yandex_reader import list_owned_folder
from app.utils.crypto import decrypt_secret
from tests.shared.file_catalog_fixtures import actor, data  # noqa: F401

pytestmark = pytest.mark.tenancy


@pytest.fixture(autouse=True)
def configure_clients(monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "read-client")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("reader"))
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_ID", "write-client")
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr("writer"))


@pytest.fixture
async def workspace(data):
    try:
        yield data
    finally:
        tenants = [tenant.id for tenant in data.tenants]
        async with async_session_maker() as session, session.begin():
            await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
            await session.execute(delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_(tenants)))
        async with async_session_maker() as session:
            assert not await session.scalar(select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id.in_(tenants)))


def grant(write):
    mode = "write" if write else "read"
    return grants.make_grant(
        dict(access_token=mode, refresh_token=mode + "-refresh", expires_in=100 if write else 3600),
        mode + "-client",
        write=write,
    )


async def snapshot(cid):
    async with async_session_maker() as session:
        row = await session.get(WorkspaceConnection, cid)
        secret = await session.get(WorkspaceConnectionSecret, cid)
        return row, decrypt_secret(secret.secret_encrypted) if secret.secret_encrypted else ""


async def test_owner_lock_race_rollback_and_single_committed_upgrade(workspace, monkeypatch):
    with actor(workspace) as args:
        owner = dict(tenant_id=args["tenant_id"], actor_id=args["actor_id"])
        [mount] = await create_yandex_connections(
            **owner, folders=[("/work", "list")], oauth_token="read", disk_grant=grant(False)
        )
        cid = mount["id"]
        row, initial = await snapshot(cid)
        revision = permissions.policy_view(row)["revision"]
        choice = dict(connection_id=cid, access="read_write", expected_revision=revision, binding="browser")
        pending = await permissions.set_root_access(**owner, **choice)
        other = await permissions.set_root_access(**owner, **choice)
        with actor(workspace, user=1) as foreign:
            with pytest.raises(ConnectionDenied):
                await permissions.set_root_access(
                    tenant_id=foreign["tenant_id"], actor_id=foreign["actor_id"], **choice
                )

        async def verify(old, new, path):
            assert (old, new, path) == ("read", "write", "disk:/work")
            # A distinct database connection cannot acquire the mount during the callback.
            async with async_session_maker() as contender:
                with pytest.raises(DBAPIError) as error:
                    await contender.execute(
                        select(WorkspaceConnection.id).where(WorkspaceConnection.id == cid).with_for_update(nowait=True)
                    )
                assert error.value.orig.sqlstate == "55P03"

        async def fail_after_flush(**kwargs):
            assert kwargs["resource_id"] == cid
            await kwargs["session"].flush()
            raise RuntimeError("synthetic audit failure")

        upgrade = dict(**owner, grant=grant(True), verify=verify)
        with monkeypatch.context() as patch:
            patch.setattr(ActionAuditEvent.objects, "record_success", fail_after_flush)
            with pytest.raises(RuntimeError, match="synthetic audit failure"):
                await permissions.replace_root_grant(**upgrade, pending=pending)
        rolled_back, secret = await snapshot(cid)
        assert rolled_back.config == row.config and secret == initial

        await permissions.replace_root_grant(**upgrade, pending=pending)
        with pytest.raises(permissions.FolderPolicyConflict):
            await permissions.replace_root_grant(**upgrade, pending=other)
        current, secret = await snapshot(cid)
        assert permissions.policy_view(current)["root_access"] == "read_write"
        assert grants.write_granted(secret) and grants.access_token(secret) == "write"
        async with async_session_maker() as session:
            events = (
                await session.scalars(
                    select(ActionAuditEvent.action).where(ActionAuditEvent.tenant_id == owner["tenant_id"])
                )
            ).all()
            assert events == ["files.policy_update"]


async def test_mixed_batch_rollback_refresh_and_concurrent_sibling_disconnect(workspace, monkeypatch):
    now = 1000
    monkeypatch.setattr(grants, "time", lambda: now)
    started, resume = asyncio.Event(), asyncio.Event()
    refreshes = []

    async def refresh(**kwargs):
        assert kwargs == dict(refresh_token="write-refresh", client_id="write-client", client_secret="writer")
        refreshes.append("write")
        started.set()
        await resume.wait()
        return dict(access_token="rotated", refresh_token="new-refresh", expires_in=600)

    def metadata(request):
        path = request.url.params["path"]
        expected = {"disk:/read": "read", "disk:/first": "rotated", "disk:/second": "rotated"}
        assert request.method == "GET" and request.headers["Authorization"] == "OAuth " + expected[path]
        return httpx.Response(200, json=dict(path=path, type="dir"))

    monkeypatch.setattr(grants, "refresh_yandex_token", refresh)
    with actor(workspace) as args:
        owner = dict(tenant_id=args["tenant_id"], actor_id=args["actor_id"])
        batch = dict(
            **owner,
            folders=[
                ("/read", "read"),
                ("/first", "read_write"),
                ("/second", "read_write"),
                ("/removed", "read_write"),
            ],
            oauth_token="read",
            disk_grant=grant(False),
            write_grant=grant(True),
        )
        with monkeypatch.context() as patch:
            patch.setattr(settings, "CREDENTIALS_KEY", "")
            with pytest.raises(RuntimeError, match="CREDENTIALS_KEY"):
                await create_yandex_connections(**batch)
        async with async_session_maker() as session:
            owned = (
                await session.scalars(
                    select(WorkspaceConnection.id).where(
                        WorkspaceConnection.tenant_id == owner["tenant_id"],
                        WorkspaceConnection.owner_user_id == owner["actor_id"],
                    )
                )
            ).all()
            assert owned == [args["connection_id"]]

        rows = await create_yandex_connections(**batch)
        read, first, second, removed = [row["id"] for row in rows]
        now += 80
        async with httpx.AsyncClient(transport=httpx.MockTransport(metadata)) as client, asyncio.timeout(15):
            reading = asyncio.create_task(list_owned_folder(**owner, connection_id=first, client=client))
            try:
                await asyncio.wait_for(started.wait(), 5)
                await list_owned_folder(**owner, connection_id=read, client=client)
                with pytest.raises(MetadataError, match="provider_unavailable"):
                    await list_owned_folder(**owner, connection_id=second, client=client)
                await WorkspaceConnectionManager().disable(
                    **owner, connection_id=removed, expected_provider="yandex_disk"
                )
                resume.set()
                await reading
                await list_owned_folder(**owner, connection_id=second, client=client)
            finally:
                resume.set()
                await asyncio.gather(reading, return_exceptions=True)
        assert refreshes == ["write"]
        assert (await snapshot(read))[1] == batch["disk_grant"]
        first_secret = (await snapshot(first))[1]
        assert grants.access_token(first_secret) == "rotated" and grants.write_granted(first_secret)
        assert (await snapshot(second))[1] == first_secret
        disabled, secret = await snapshot(removed)
        assert not disabled.is_active and not secret
