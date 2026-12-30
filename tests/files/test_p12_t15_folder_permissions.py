"""Real owner/tenant persistence and app middleware for restrictive-only folder edits."""

import re
import secrets

import httpx
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import delete, select, text, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.integrations.file_workspace.policy import FileOperation
from app.main import create_application
from app.models import ActionAuditEvent, TenantUser, User, WorkspaceConnection
from app.models.managers.file_catalog_manager import FileCatalogManager
from app.models.managers.file_content_manager import FileContentManager
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace import folder_permissions as service
from app.services.file_workspace.yandex_reader import _stored_policy
from tests.shared.file_catalog_fixtures import actor, admit, configure, data, page  # noqa: F401

pytestmark = pytest.mark.tenancy
catalog = FileCatalogManager()


@pytest.fixture(autouse=True)
async def purge_audit(data):
    yield
    async with async_session_maker() as session, session.begin():
        await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
        await session.execute(
            delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_([t.id for t in data.tenants]))
        )
    async with async_session_maker() as session:
        assert not (
            await session.scalars(
                select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id.in_([t.id for t in data.tenants]))
            )
        ).all()


async def edit(args, path, access, revision=None):
    current = await service.get_folder_permissions(**args)
    return await service.set_folder_permissions(
        **args, path=path, access=access, expected_revision=revision or current["revision"]
    )


async def test_inherited_deny_siblings_cached_catalog_and_recovery(data):
    with actor(data) as args:
        await admit(args, "secret.txt", folder="/work/private")
        await admit(args, "visible.txt", folder="/work/public")
        secret = (await catalog.list_page(**args, query="secret"))["items"][0]
        download = await FileContentManager(enabled=True).authorize(**args, object_id=secret["id"])
        await edit(args, "/work/private", "none")
        with pytest.raises(ConnectionDenied):
            await FileContentManager(enabled=True).authorize(**args, object_id=secret["id"], previous=download)
        await edit(args, "/work/private/child", "read_only")
        child = await service.get_folder_permissions(**args, path="/work/private/child")
        assert not child["list_allowed"] and not child["read_allowed"]
        assert child["denied_by"] == {"list": ["disk:/work/private"], "read": ["disk:/work/private"]}
        assert [r["name"] for r in (await catalog.list_page(**args))["items"]] == ["visible.txt"]
        assert (await catalog.list_page(**args, query="secret"))["items"] == []
        with pytest.raises(ConnectionDenied):
            await catalog.detail(**args, object_id=secret["id"])
        await edit(args, "/work/private", "read_only")
        assert (await catalog.detail(**args, object_id=secret["id"]))["name"] == "secret.txt"
        with pytest.raises(ConnectionDenied):
            await FileContentManager(enabled=True).authorize(**args, object_id=secret["id"], previous=download)


async def test_revoke_then_restore_never_revives_queued_ticket_or_binding(data):
    with actor(data) as args:
        ticket = await catalog.begin_page(**args, folder="/work")
        async with async_session_maker() as session:
            before = _stored_policy((await session.get(WorkspaceConnection, args["connection_id"])).config).binding()
        await edit(args, "/work", "none")
        assert (await service.get_folder_permissions(**args))["read_allowed"] is False
        await edit(args, "/work", "read_only")
        with pytest.raises(ConnectionDenied):
            await catalog.admit_page(**args, ticket=ticket, page=page("late.txt"))
        async with async_session_maker() as session:
            policy = _stored_policy((await session.get(WorkspaceConnection, args["connection_id"])).config)
        assert policy.binding() != before
        for operation in (FileOperation.CREATE, FileOperation.MODIFY, FileOperation.DELETE):
            assert not policy.permits("/work/file", operation)


async def test_conflict_and_transactional_audit_failure(data, monkeypatch):
    with actor(data) as args:
        initial = await service.get_folder_permissions(**args)
        changed = await edit(args, "/work/private", "none")
        with pytest.raises(service.FolderPolicyConflict):
            await edit(args, "/work", "none", initial["revision"])
        async with async_session_maker() as session:
            events = (
                await session.scalars(select(ActionAuditEvent).where(ActionAuditEvent.tenant_id == args["tenant_id"]))
            ).all()
        assert len(events) == 1
        assert (events[0].actor_id, events[0].resource_id, events[0].action) == (
            str(args["actor_id"]),
            str(args["connection_id"]),
            "files.policy_update",
        )

        async def fail(**kwargs):
            raise RuntimeError("synthetic audit failure")

        monkeypatch.setattr(ActionAuditEvent.objects, "record_success", fail)
        with pytest.raises(RuntimeError):
            await edit(args, "/work", "none")
        assert (await service.get_folder_permissions(**args))["revision"] == changed["revision"]


@pytest.mark.parametrize("user,tenant", [(1, 0), (0, 1), (1, 1)])
async def test_foreign_actor_tenant_and_owner_denied(data, user, tenant):
    with actor(data) as args:
        revision = (await service.get_folder_permissions(**args))["revision"]
    with actor(data, user=user, tenant=tenant) as args:
        with pytest.raises(ConnectionDenied):
            await service.get_folder_permissions(**args)
        with pytest.raises(ConnectionDenied):
            await service.set_folder_permissions(**args, path="/work", access="none", expected_revision=revision)


@pytest.mark.parametrize(
    "config",
    [
        {"file_policy": None},
        {},
        {"file_policy": {}},
        {"file_policy": {"version": 1, "root": "/work", "restrictions": [], "epoch": "bad"}},
    ],
)
async def test_missing_corrupt_unknown_policy_denied(data, config):
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(WorkspaceConnection).where(WorkspaceConnection.id == data.connections[0]).values(config=config)
        )
    with actor(data) as args:
        with pytest.raises(ConnectionDenied):
            await service.get_folder_permissions(**args)


async def test_validation_and_membership_revocation(data):
    with actor(data) as args:
        for path, access in (("/outside", "none"), ("/work/../private", "none"), ("/work", "delete")):
            with pytest.raises(service.FolderPolicyInputError):
                await edit(args, path, access)
        revision = (await service.get_folder_permissions(**args))["revision"]
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == args["tenant_id"], TenantUser.user_id == args["actor_id"])
                .values(is_active=False)
            )
        with pytest.raises(ConnectionDenied):
            await service.set_folder_permissions(**args, path="/work", access="none", expected_revision=revision)


@pytest.fixture
async def web(data, monkeypatch):
    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", True)
    password = secrets.token_urlsafe(24)
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(User)
            .where(User.id.in_([u.id for u in data.users]))
            .values(hashed_password=get_password_hash(password))
        )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_application()), base_url="https://testserver", follow_redirects=False
    ) as client:

        async def login(index):
            client.cookies.clear()
            response = await client.get("/login")
            csrf = re.search(r'name="_csrf" value="([^\"]+)"', response.text).group(1)
            response = await client.post(
                "/login", data={"username": data.users[index].username, "password": password, "_csrf": csrf}
            )
            assert response.status_code in (302, 303)

        await login(0)
        yield client, login


def form_values(response, access):
    html = BeautifulSoup(response.text, "html.parser")
    forms = html.select('[data-folder-permissions] form[method="post"]')
    assert len(forms) == 1
    form = forms[0]
    assert len(form.select('input[name="path"]')) == 1
    assert form.select_one(f'button[name="access"][value="{access}"]')
    return {**{item["name"]: item.get("value", "") for item in form.select("input[name]")}, "access": access}


async def test_authenticated_editor_csrf_stale_form_and_foreign_owner(data, web, monkeypatch):
    client, login = web
    url = f"/knowledge/folders/{data.connections[0]}/permissions"
    response = await client.get(url)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    assert "Создание, изменение и удаление файлов выключены" in response.text
    assert "p12t12-synthetic-token" not in response.text
    values = form_values(response, "none")
    assert (await client.post(url, data={**values, "_csrf": "bad"})).status_code == 403
    assert (await client.post(url, data={**values, "revision": "0" * 64})).status_code == 403
    assert (await client.post(url, data={**values, "delete": "1"})).status_code == 403
    assert (await client.post(url, data=values)).status_code == 303
    assert (await client.post(url, data=values)).status_code == 409
    denied = await client.get(url)
    assert denied.status_code == 200 and "запрещён" in denied.text
    # A root denial must not prevent the owner from recovering through settings.
    restore = form_values(denied, "read_only")
    assert (await client.post(url, data=restore)).status_code == 303
    await login(1)
    assert (await client.get(url)).status_code == 404
    assert (await client.post(url, data=restore)).status_code == 403
    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", False)
    assert (await client.get(url)).status_code == 404
    assert (await client.post(url, data=restore)).status_code == 404


async def test_editable_subfolder_path_and_both_actions(data, web):
    client, _ = web
    url = f"/knowledge/folders/{data.connections[0]}/permissions"
    response = await client.get(url)
    deny = form_values(response, "none")
    # Normal user input: edit the visible path without a separate inspection GET.
    assert deny["path"] == "disk:/work"
    assert (await client.post(url, data={**deny, "path": "/elsewhere"})).status_code == 400
    assert (await client.post(url, data={**deny, "access": "delete"})).status_code == 400
    assert (await client.post(url, data={**deny, "path": "/work/private"})).status_code == 303
    with actor(data) as args:
        private = await service.get_folder_permissions(**args, path="/work/private")
        sibling = await service.get_folder_permissions(**args, path="/work/public")
    assert not private["list_allowed"] and not private["read_allowed"]
    assert sibling["list_allowed"] and sibling["read_allowed"]
    # The old rendered revision must not admit another edit.
    assert (await client.post(url, data={**deny, "path": "/work/public"})).status_code == 409
    response = await client.get(url)
    restore = form_values(response, "read_only")
    assert (await client.post(url, data={**restore, "path": "/work/private"})).status_code == 303
    with actor(data) as args:
        private = await service.get_folder_permissions(**args, path="/work/private")
    assert private["list_allowed"] and private["read_allowed"]


async def test_audit_prevents_lossy_downgrade_and_uses_plan_retention(data):
    from datetime import datetime, timedelta, timezone

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.core.database import engine
    from tests.fixtures.historical.versions import p12t15_folder_policy_audit as migration
    from tests.support.schema_guard import require_isolated_schema

    schema = require_isolated_schema()
    with actor(data) as args:
        await edit(args, "/work/private", "none")
        # The release graph starts at baseline_0191. Exercise the frozen migration's
        # actual PostgreSQL guard without pointing a historical graph at a release DB.
        version = text(f'SELECT version_num FROM "{schema}".alembic_version')
        with engine.connect() as connection:
            before = connection.scalar(version)
            assert before
        with pytest.raises(ValueError, match="requires_expired_events"):
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
        with engine.connect() as connection:
            assert connection.scalar(version) == before
        async with async_session_maker() as session, session.begin():
            count = await ActionAuditEvent.objects.delete_expired(
                now=datetime.now(timezone.utc) + timedelta(days=366), session=session
            )
            assert count == 1


async def test_viewer_cannot_manage_policy(data):
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == data.tenants[0].id, TenantUser.user_id == data.users[0].id)
            .values(role_id=data.roles["viewer"])
        )
    with actor(data) as args:
        with pytest.raises(ConnectionDenied):
            await service.get_folder_permissions(**args)


async def test_root_selector_preserves_nested_denials_and_rejects_stale_foreign_or_hidden(data):
    with actor(data) as args:
        initial = await edit(args, "/work/private", "none")
        with pytest.raises(ConnectionDenied):
            await service.set_root_access(**args, access="read", expected_revision=initial["revision"])
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id == args["connection_id"])
                .values(state="verified")
            )
        limited = await service.set_root_access(**args, access="list", expected_revision=initial["revision"])
        assert limited["list_allowed"] and not limited["read_allowed"]
        with pytest.raises(service.FolderPolicyConflict):
            await service.set_root_access(**args, access="read", expected_revision=initial["revision"])
        with pytest.raises(service.FolderPolicyInputError):
            await service.set_root_access(**args, access="write", expected_revision=limited["revision"])
        for user, tenant in ((1, 0), (0, 1)):
            with actor(data, user=user, tenant=tenant) as foreign:
                with pytest.raises(ConnectionDenied):
                    await service.set_root_access(**foreign, access="read", expected_revision=limited["revision"])
        restored = await service.set_root_access(**args, access="read", expected_revision=limited["revision"])
        assert restored["read_allowed"] and restored["rules"] == initial["rules"]
        assert not (await service.get_folder_permissions(**args, path="/work/private"))["list_allowed"]
        hidden = await edit(args, "/work", "none")
        with pytest.raises(ConnectionDenied):
            await service.set_root_access(**args, access="read", expected_revision=hidden["revision"])
