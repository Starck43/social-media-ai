"""Local-only PostgreSQL evidence for T48, with no live provider or production data."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.core.config import settings
from app.core.database import async_session_maker
from app.integrations.file_workspace.policy import FileOperation
from app.integrations.file_workspace.yandex_disk import DiskPage
from app.models import ActionAuditEvent, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.managers import yandex_disk_grant as grants
from app.models.managers.workspace_connection_manager import (
    ConnectionDenied,
    WorkspaceConnectionManager,
    yandex_service_revision,
)
from app.services.file_workspace import folder_permissions, yandex_picker
from app.services.file_workspace.connections import create_yandex_connections
from app.services.file_workspace.yandex_reader import _stored_policy
from app.utils.crypto import decrypt_secret
from app.web import settings as web
from tests.shared.file_catalog_fixtures import actor, data  # noqa: F401

pytestmark = pytest.mark.tenancy


@pytest.fixture(autouse=True)
def configure_isolated_credentials(monkeypatch):
    # This test is deliberately NOT source-only. Never bypass the root DB guard.
    assert settings.DB_SCHEMA == "test_schema"
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "fixture-reader")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("fixture-only"))

    async def forbid_refresh(**kwargs):
        raise AssertionError("Unexpected provider refresh in local-only test")

    monkeypatch.setattr(grants, "refresh_yandex_token", forbid_refresh)


@pytest.fixture
async def workspace(data):
    try:
        yield data
    finally:
        tenants = [tenant.id for tenant in data.tenants]
        async with async_session_maker() as session, session.begin():
            ids = (
                await session.scalars(select(WorkspaceConnection.id).where(WorkspaceConnection.tenant_id.in_(tenants)))
            ).all()
            # Same audit cleanup mechanism as the accepted T23 DB fixture.
            await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
            await session.execute(delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_(tenants)))
            await session.execute(delete(WorkspaceConnection).where(WorkspaceConnection.tenant_id.in_(tenants)))
        async with async_session_maker() as session:
            assert not await session.scalar(
                select(WorkspaceConnection.id).where(WorkspaceConnection.tenant_id.in_(tenants))
            )
            assert not await session.scalar(
                select(WorkspaceConnectionSecret.connection_id).where(WorkspaceConnectionSecret.connection_id.in_(ids))
            )
            assert not await session.scalar(select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id.in_(tenants)))
        # The shared data fixture verifies its synthetic users/tenants/memberships are removed.


def grant(token):
    return grants.make_grant(
        dict(access_token=token, refresh_token=token + "-fixture-refresh", expires_in=3600),
        "fixture-reader",
    )


async def donor(owner, root, token):
    [mount] = await create_yandex_connections(
        **owner, folders=[(root, "list")], oauth_token=token, disk_grant=grant(token)
    )
    return mount["id"]


async def owned_rows(owner):
    async with async_session_maker() as session:
        return (
            await session.scalars(
                select(WorkspaceConnection)
                .where(
                    WorkspaceConnection.tenant_id == owner["tenant_id"],
                    WorkspaceConnection.owner_user_id == owner["actor_id"],
                    WorkspaceConnection.provider_id == "yandex_disk",
                )
                .order_by(WorkspaceConnection.id)
            )
        ).all()


async def snapshot(cid):
    async with async_session_maker() as session:
        row = await session.get(WorkspaceConnection, cid)
        secret = await session.get(WorkspaceConnectionSecret, cid)
        return row, secret.secret_encrypted


def settings_client(workspace, owner, connection_id, revision):
    """Real FastAPI route + real DB/service; only browser identity is a fixture."""
    app = FastAPI()
    app.include_router(web.router)
    app.state.csrf_manager = CSRFTokenManager("fixture-t48-csrf")
    session_id = "fixture-t48-browser"

    @app.middleware("http")
    async def browser_identity(request, call_next):
        request.scope["session"] = {SESSION_ID_KEY: session_id}
        request.state.tenant_id = owner["tenant_id"]
        request.state.tenant = workspace.tenants[0]
        request.state.web_user = workspace.users[0]
        request.state.memberships = [
            SimpleNamespace(user_id=owner["actor_id"], tenant_id=owner["tenant_id"], channel="web", is_active=True)
        ]
        request.state.web_perms = SimpleNamespace(can=lambda model, action: True)
        return await call_next(request)

    csrf = app.state.csrf_manager.generate_token(
        session_id=f"yandex-browse:{session_id}:{owner['actor_id']}:{owner['tenant_id']}"
    )
    form = {
        "_csrf": csrf,
        "actor_id": str(owner["actor_id"]),
        "tenant_id": str(owner["tenant_id"]),
        "revision": revision,
    }
    path = f"/settings/yandex-connections/{connection_id}/picker/save"
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://fixture.test",
        headers={"X-App-User": str(owner["actor_id"]), "X-App-Workspace": str(owner["tenant_id"])},
    )
    return client, path, form


def selection(*folders):
    return json.dumps([{"path": path, "access": mode} for path, mode in folders])


async def test_existing_picker_batch_persistence_scoping_and_reopen(workspace, monkeypatch):
    calls = []

    async def metadata(client, *, token, folder, policy, **kwargs):
        assert token == "fixture-owner-token"
        assert policy.permits(folder, FileOperation.LIST)
        calls.append(folder)
        return DiskPage((), None)

    monkeypatch.setattr(yandex_picker, "list_folder", metadata)
    with actor(workspace) as args:
        owner = dict(tenant_id=args["tenant_id"], actor_id=args["actor_id"])
        initial = await donor(owner, "/Donor", "fixture-owner-token")
        separate = await donor(owner, "/Separate", "fixture-other-token")
        sources = {source["id"]: source for source in await yandex_picker.yandex_picker_sources(**owner)}
        assert set(sources) == {initial, separate}
        revision = sources[initial]["revision"]
        before = {row.id for row in await owned_rows(owner)}
        client, path, form = settings_client(workspace, owner, initial, revision)
        async with client:
            for bad in (
                selection(("/", "read")),
                selection(("/Donor/Nested", "read")),
                selection(("/NoWrite", "read_write")),
                selection(("/One", "list"), ("/One/Nested", "read")),
            ):
                assert (await client.post(path, data={**form, "choices": bad})).status_code == 400
            assert not calls
            assert {row.id for row in await owned_rows(owner)} == before
            reply = await client.post(path, data={**form, "choices": selection(("/Names", "list"), ("/Read", "read"))})
            assert reply.status_code == 200 and reply.json() == {"ok": True}
        assert set(calls) == {"/Names", "/Read"}
        fresh = {source["id"]: source for source in await yandex_picker.yandex_picker_sources(**owner)}
        assert set(fresh) == {initial, separate}
        assert fresh[separate]["roots"] == ["/Separate"]
        group = {mount["path"]: mount for mount in fresh[initial]["mounts"]}
        assert set(group) == {"/Donor", "/Names", "/Read"}
        assert group["/Names"]["access"] == "list" and group["/Read"]["access"] == "read"
        source_row, source_cipher = await snapshot(initial)
        for root, access in (("/Names", "list"), ("/Read", "read")):
            row, cipher = await snapshot(group[root]["id"])
            assert row.is_active and row.state == "verified"
            assert grants.grant_group_key(row.account_key) == grants.grant_group_key(source_row.account_key)
            assert folder_permissions.policy_view(row)["root_access"] == access
            assert not row.config["file_policy"].get("write_consent")
            # The persisted policy is the same restrictive policy consumed by the runtime reader.
            policy = _stored_policy(row.config)
            nested = root + "/nested/example.txt"
            assert policy.permits(nested, FileOperation.LIST)
            assert policy.permits(nested, FileOperation.READ) == (access == "read")
            assert not policy.permits("/Separate/example.txt", FileOperation.LIST)
            assert cipher == source_cipher and grants.access_token(decrypt_secret(cipher)) == "fixture-owner-token"
        with actor(workspace, user=1) as foreign:
            with pytest.raises(ConnectionDenied):
                await yandex_picker.save_yandex_picker(
                    tenant_id=foreign["tenant_id"],
                    actor_id=foreign["actor_id"],
                    connection_id=initial,
                    revision=revision,
                    folders=[("/Foreign", "read")],
                )
        with actor(workspace, tenant=1) as foreign_space:
            with pytest.raises(ConnectionDenied):
                await yandex_picker.save_yandex_picker(
                    tenant_id=foreign_space["tenant_id"],
                    actor_id=foreign_space["actor_id"],
                    connection_id=initial,
                    revision=revision,
                    folders=[("/ForeignSpace", "read")],
                )
        revoked = group["/Read"]["id"]
        await WorkspaceConnectionManager().disable(**owner, connection_id=revoked, expected_provider="yandex_disk")
        fresh = {source["id"]: source for source in await yandex_picker.yandex_picker_sources(**owner)}
        assert "/Read" not in fresh[initial]["roots"]
        row, cipher = await snapshot(revoked)
        assert not row.is_active and row.state == "disabled" and not cipher
        assert len(calls) == 2
        assert len(await owned_rows(owner)) == len(before) + 2


async def test_existing_picker_cancel_and_stale_service_disconnect_race(workspace, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def metadata(client, *, token, folder, policy, **kwargs):
        assert token == "fixture-owner-token" and policy.permits(folder, FileOperation.LIST)
        entered.set()
        await release.wait()
        return DiskPage((), None)

    monkeypatch.setattr(yandex_picker, "list_folder", metadata)
    manager = WorkspaceConnectionManager()
    with actor(workspace) as args:
        owner = dict(tenant_id=args["tenant_id"], actor_id=args["actor_id"])
        cid = await donor(owner, "/Donor", "fixture-owner-token")
        (source,) = await yandex_picker.yandex_picker_sources(**owner)
        before = {row.id for row in await owned_rows(owner)}
        initial_service_revision = yandex_service_revision(before)
        client, path, form = settings_client(workspace, owner, cid, source["revision"])
        async with client, asyncio.timeout(30):
            cancelled = asyncio.create_task(
                client.post(path, data={**form, "choices": selection(("/Cancelled", "read"))})
            )
            await asyncio.wait_for(entered.wait(), 5)
            cancelled.cancel()
            (result,) = await asyncio.gather(cancelled, return_exceptions=True)
            assert isinstance(result, asyncio.CancelledError)
            assert {row.id for row in await owned_rows(owner)} == before
            entered.clear()
            release.clear()
            saving = asyncio.create_task(client.post(path, data={**form, "choices": selection(("/Race", "read"))}))
            disconnecting = None
            try:
                await asyncio.wait_for(entered.wait(), 5)
                # Real second PostgreSQL connection cannot acquire the donor row while the save is verifying.
                async with async_session_maker() as contender:
                    with pytest.raises(DBAPIError) as error:
                        await contender.execute(
                            select(WorkspaceConnection.id)
                            .where(WorkspaceConnection.id == cid)
                            .with_for_update(nowait=True)
                        )
                    assert error.value.orig.sqlstate == "55P03"
                disconnecting = asyncio.create_task(
                    manager.disable_yandex_service(**owner, revision=initial_service_revision)
                )
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(disconnecting), 0.15)
                release.set()
                reply = await saving
                assert reply.status_code == 200 and reply.json() == {"ok": True}
                # The stale service disconnect cannot consume a now-expanded mount set or partially revoke it.
                with pytest.raises(ConnectionDenied):
                    await disconnecting
            finally:
                release.set()
                tasks = [task for task in (saving, disconnecting) if task is not None]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            active = {row.id for row in await owned_rows(owner) if row.is_active}
            assert active > before and len(active) == len(before) + 1
            await manager.disable_yandex_service(**owner, revision=yandex_service_revision(active))
            assert not await yandex_picker.yandex_picker_sources(**owner)
            reply = await client.post(path, data={**form, "choices": selection(("/AfterDisconnect", "read"))})
            assert reply.status_code == 403
            assert len(await owned_rows(owner)) == len(active)
            for mount in active:
                row, cipher = await snapshot(mount)
                assert not row.is_active and row.state == "disabled" and not cipher
