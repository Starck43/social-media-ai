"""Settings and isolated task choices with real policy rows and synthetic Yandex metadata."""

import asyncio
import json
import re
import secrets

import httpx
import pytest
from sqlalchemy import delete, select, text, update

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.hashing import get_password_hash
from app.integrations.file_workspace.policy import FileOperation
from app.integrations.task_resources import validate_operation_selection
from app.main import create_application
from app.models import ActionAuditEvent, TenantUser, User, WorkspaceConnection
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace import folder_scopes as service
from app.services.file_workspace.folder_permissions import (
    FolderPolicyConflict,
    get_folder_permissions,
)
from app.services.task_source_eligibility import disk_choices
from tests.shared.file_catalog_fixtures import actor, configure, data  # noqa: F401

pytestmark = pytest.mark.tenancy


@pytest.fixture(autouse=True)
async def verified_connections(data):
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(WorkspaceConnection).where(WorkspaceConnection.id.in_(data.connections)).values(state="verified")
        )
    yield
    async with async_session_maker() as session, session.begin():
        await session.execute(text("SELECT set_config('app.action_audit_retention', 'on', true)"))
        await session.execute(
            delete(ActionAuditEvent).where(ActionAuditEvent.tenant_id.in_([t.id for t in data.tenants]))
        )
    async with async_session_maker() as session:
        assert not await session.scalar(
            select(ActionAuditEvent.id).where(ActionAuditEvent.tenant_id.in_([t.id for t in data.tenants])).limit(1)
        )


@pytest.fixture
async def upstream():
    calls = []

    def respond(request):
        assert request.url.host == "cloud-api.yandex.net"
        assert request.method == "GET" and request.headers["Authorization"] == "OAuth p12t12-synthetic-token"
        path, offset = request.url.params["path"], int(request.url.params["offset"])
        calls.append((path, offset))
        dirs = {"disk:/work": ["A", "B"], "disk:/work/A": ["Child"], "disk:/work/B": []}[path]
        assert offset == 0
        items = [{"path": f"{path}/{name}", "name": name, "type": "dir"} for name in dirs]
        items.append({"path": f"{path}/file.txt", "name": "file.txt", "type": "file"})
        return httpx.Response(200, json={"path": path, "type": "dir", "_embedded": {"items": items, "offset": offset}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        yield client, calls


def directory_rows(view):
    return {row["label"]: row for row in view["items"]}


async def choices(args, client, *, caller=service.SETTINGS_CALLER, browser="dialog-1", token=""):
    return await service.list_folder_choices(**args, client=client, caller=caller, browser=browser, token=token)


async def finish(args, *tokens, caller=service.SETTINGS_CALLER, browser="dialog-1", access="read"):
    return await service.return_folder_choices(**args, caller=caller, browser=browser, tokens=tokens, access=access)


async def test_folder_only_atomic_return_narrowed_caller_and_account_identity(data, upstream):
    client, calls = upstream
    with actor(data) as args:
        view = await choices(args, client)
        rows = directory_rows(view)
        assert set(rows) == {"A", "B"} and calls == [("disk:/work", 0)]
        a, b = rows["A"], rows["B"]
        assert a["ref"] != b["ref"]
        narrow = service.FolderCaller("isolated-caller", frozenset({("disk:/work/A", FileOperation.READ)}))
        narrowed = directory_rows(await choices(args, client, caller=narrow))
        assert set(narrowed) == {"A"}
        with pytest.raises(ConnectionDenied):
            await finish(args, narrowed["A"]["choice"], b["choice"], caller=narrow)
        # Atomic refusal did not consume the accepted sibling; reuse is denied after success.
        assert await finish(args, narrowed["A"]["choice"], caller=narrow) == [a["ref"]]
        with pytest.raises(ConnectionDenied):
            await finish(args, narrowed["A"]["choice"], caller=narrow)
        with pytest.raises(ConnectionDenied):
            await finish(args, a["choice"], b["choice"], browser="parallel-dialog")
        assert await finish(args, a["choice"], b["choice"]) == [a["ref"], b["ref"]]
        with pytest.raises(ConnectionDenied):
            await choices(args, client, token="disk:/work/A")
    with actor(data, user=1, connection=1) as other:
        other_a = directory_rows(await choices(other, client))["A"]
        assert other_a["ref"] != a["ref"]
    with actor(data, user=1) as foreign:
        with pytest.raises(ConnectionDenied):
            await choices(foreign, client)
        with pytest.raises(ConnectionDenied):
            await finish(foreign, a["choice"])


async def test_narrow_read_scope_can_navigate_ancestor_without_return_rights(data, upstream):
    client, calls = upstream
    caller = service.FolderCaller("nested-read-only", frozenset({("disk:/work/A/Child", FileOperation.READ)}))
    with actor(data) as args:
        root = await choices(args, client, caller=caller)
        assert set(directory_rows(root)) == {"A"}
        ancestor = directory_rows(root)["A"]
        for row in (root["current"], ancestor):
            assert row["navigation_allowed"]
            assert not row["list_allowed"] and not row["read_allowed"]
            for access in ("list", "read"):
                with pytest.raises(ConnectionDenied):
                    await finish(args, row["choice"], caller=caller, access=access)
        page = await choices(args, client, caller=caller, token=ancestor["choice"])
        child = directory_rows(page)["Child"]
        assert child["navigation_allowed"] and child["read_allowed"] and not child["list_allowed"]
        with pytest.raises(ConnectionDenied):
            await finish(args, child["choice"], caller=caller, access="list")
        assert await finish(args, child["choice"], caller=caller, access="read") == [child["ref"]]
        back = await choices(args, client, caller=caller, token=page["parent"]["choice"])
        assert back["current"]["ref"] == root["current"]["ref"]
        assert calls == [("disk:/work", 0), ("disk:/work/A", 0), ("disk:/work", 0)]


async def test_list_read_revocation_conflict_siblings_and_no_replay_after_restore(data, upstream):
    client, _ = upstream
    await configure(data, restrictions=[{"path": "disk:/work/B", "deny": ["read"]}])
    with actor(data) as args:
        first = directory_rows(await choices(args, client))
        assert first["B"]["list_allowed"] and not first["B"]["read_allowed"]
        with pytest.raises(ConnectionDenied):
            await finish(args, first["A"]["choice"], first["B"]["choice"])
        assert await finish(args, first["B"]["choice"], access="list") == [first["B"]["ref"]]
        before = directory_rows(await choices(args, client, browser="parallel"))
        result, conflict = await asyncio.gather(
            service.edit_folder_choice(**args, browser="dialog-1", token=first["A"]["choice"], restore=False),
            # Same semantic change; a different form with stale revision must not overwrite it.
            service.edit_folder_choice(**args, browser="parallel", token=before["A"]["choice"], restore=False),
            return_exceptions=True,
        )
        winner = result if isinstance(result, dict) else conflict
        loser = conflict if isinstance(result, dict) else result
        assert isinstance(winner, dict) and isinstance(loser, FolderPolicyConflict)
        with pytest.raises(FolderPolicyConflict):
            await finish(args, before["B"]["choice"], browser="parallel", access="list")
        refreshed = directory_rows(await choices(args, client))
        assert set(refreshed) == {"B"} and refreshed["B"]["ref"] == first["B"]["ref"]
        assert refreshed["B"]["list_allowed"] and not refreshed["B"]["read_allowed"]
        assert await finish(args, refreshed["B"]["choice"], access="list") == [first["B"]["ref"]]
        management = await service.settings_folder_scope(**args, browser="dialog-1")
        blocked_a = {row["label"]: row for row in management["restrictions"]}["A"]
        await service.edit_folder_choice(**args, browser="dialog-1", token=blocked_a["choice"], restore=True)
        with pytest.raises(FolderPolicyConflict):
            await finish(args, first["A"]["choice"])
        restored_a = directory_rows(await choices(args, client))["A"]
        assert restored_a["ref"] == first["A"]["ref"]
        assert await finish(args, restored_a["choice"]) == [first["A"]["ref"]]


async def test_parent_denial_persists_and_viewer_connection_state_rechecked(data, upstream):
    client, calls = upstream
    await configure(
        data,
        restrictions=[
            {"path": "disk:/work/A", "deny": ["list", "read"]},
            {"path": "disk:/work/A/Child", "deny": ["list", "read"]},
        ],
    )
    with actor(data) as args:
        management = await service.settings_folder_scope(**args, browser="dialog-1")
        child = {row["label"]: row for row in management["restrictions"]}["A/Child"]
        await service.edit_folder_choice(**args, browser="dialog-1", token=child["choice"], restore=True)
        child_policy = await get_folder_permissions(**args, path="disk:/work/A/Child")
        assert not child_policy["list_allowed"] and not child_policy["read_allowed"]
        assert child_policy["denied_by"]["read"] == ["disk:/work/A"]
        b = directory_rows(await choices(args, client))["B"]
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id == args["connection_id"])
                .values(state="unverified")
            )
        with pytest.raises(ConnectionDenied):
            await finish(args, b["choice"])
        with pytest.raises(ConnectionDenied):
            await choices(args, client)
        assert calls == [("disk:/work", 0)]
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id == args["connection_id"])
                .values(state="verified")
            )
            await session.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == args["tenant_id"], TenantUser.user_id == args["actor_id"])
                .values(role_id=data.roles["viewer"])
            )
        with pytest.raises(ConnectionDenied):
            await finish(args, b["choice"])


async def test_authenticated_settings_routes_csrf_scope_and_foreign_viewer(data, upstream, monkeypatch):
    monkeypatch.setattr(settings, "FILE_CATALOG_UI_ENABLED", True)
    provider_client, calls = upstream
    # Inject only the provider transport, leaving owner/DB/CSRF/policy code intact.
    from app.services.file_workspace import yandex_reader

    monkeypatch.setattr(yandex_reader, "YandexMetadataClient", lambda: provider_client)
    password = secrets.token_urlsafe(24)
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(User)
            .where(User.id.in_([u.id for u in data.users]))
            .values(hashed_password=get_password_hash(password))
        )
    app = create_application()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as client:

        async def login(index):
            client.cookies.clear()
            html = await client.get("/login")
            csrf = re.search(r'name="_csrf" value="([^"]+)"', html.text).group(1)
            response = await client.post(
                "/login", data={"username": data.users[index].username, "password": password, "_csrf": csrf}
            )
            assert response.status_code in (302, 303)

        await login(0)
        url = f"/web/knowledge/folders/{data.connections[0]}/selections"
        response = await client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
        control = response.json()
        other = (await client.get(url)).json()
        form = {
            "_csrf": control["csrf"],
            "scope": control["scope"],
            "action": "list",
            "choice": "",
            "choices": "[]",
            "offset": "0",
            "access": "read",
        }
        assert (await client.post(url, data={**form, "_csrf": "invalid"})).status_code == 403
        assert (await client.post(url, data={**form, "scope": other["scope"]})).status_code == 403
        assert (await client.post(url, data={**form, "path": "/elsewhere"})).status_code == 403
        assert not calls
        response = await client.post(url, data=form)
        assert response.status_code == 200 and "file.txt" not in response.text and "disk:/" not in response.text
        rows = directory_rows(response.json())
        choose = {**form, "action": "return", "choices": json.dumps([rows[key]["choice"] for key in ("A", "B")])}
        assert (
            await client.post(url, data={**choose, "_csrf": other["csrf"], "scope": other["scope"]})
        ).status_code == 404
        assert (await client.post(url, data=choose)).json() == {"refs": [rows[key]["ref"] for key in ("A", "B")]}
        assert (await client.post(url, data=choose)).status_code == 404
        await login(1)
        assert (await client.get(url)).status_code == 404
        assert (await client.post(url, data=form)).status_code == 403


async def task_caller(args, *folders):
    # An isolated host restricts the discovered account to exact server-owned paths.
    async with async_session_maker() as session:
        rows, _ = await disk_choices(session, (args["tenant_id"], args["actor_id"]))
    (disk,) = rows
    assert not disk["selected"] and disk["binding"]["path"] == "disk:/work"
    draft = {
        "revision": "grant-1",
        "bindings": tuple({**disk["binding"], "path": "disk:/work/" + folder} for folder in folders),
    }

    async def current_scope(session, **identity):
        assert session.in_transaction() and identity == args
        return service.TaskFolderScope(**draft)

    return service.TaskFolderCaller("draft-1", current_scope), draft


async def test_task_picker_returns_only_explicit_pinned_list_bindings(data, upstream):
    client, _ = upstream
    with actor(data) as args:
        caller, draft = await task_caller(args, "A/Child", "B")
        opened = await service.task_folder_scope(**args, caller=caller, browser="dialog-1")
        assert opened["root_list_allowed"] and opened["user_id"] == args["actor_id"]
        assert opened["tenant_id"] == args["tenant_id"] and "restrictions" not in opened
        page = await choices(args, client, caller=caller)
        assert opened["revision"] == page["revision"]
        assert "disk:/" not in json.dumps(page) and "credential_pin" not in json.dumps(page)
        rows = directory_rows(page)
        a, b = rows["A"], rows["B"]
        assert a["navigation_allowed"] and not a["list_allowed"]
        child = directory_rows(await choices(args, client, caller=caller, token=a["choice"]))["Child"]
        assert all(row["list_allowed"] and not row["read_allowed"] for row in (b, child))
        for access, row in (("read", child), ("write", child), ("list", a), ("list", page["current"])):
            with pytest.raises(ConnectionDenied):
                await finish(args, row["choice"], caller=caller, access=access)
        selected = await finish(args, b["choice"], child["choice"], caller=caller, access="list")
        assert selected.refs == [b["ref"], child["ref"]]
        assert selected.bindings == list(reversed(draft["bindings"]))
        async with async_session_maker() as session:
            checked = await validate_operation_selection(
                session,
                tenant_id=args["tenant_id"],
                actor_id=args["actor_id"],
                operation="disk.list_folder",
                bindings=selected.bindings,
            )
        assert checked.selected and checked.runnable and len(set(checked.binding_ids)) == 2
        with pytest.raises(ConnectionDenied):
            await finish(args, child["choice"], caller=caller, access="list")


async def test_task_picker_isolates_settings_siblings_and_rechecks_current_grant(data, upstream):
    client, calls = upstream
    with actor(data) as args:
        caller, draft = await task_caller(args, "A")
        settings_b = directory_rows(await choices(args, client))["B"]
        narrow = directory_rows(await choices(args, client, caller=caller))
        assert set(narrow) == {"A"}
        token = narrow["A"]["choice"]
        other = service.TaskFolderCaller("draft-2", caller.load_scope)
        with pytest.raises(ConnectionDenied):
            await choices(args, client, caller=caller, token=settings_b["choice"])
        with pytest.raises(ConnectionDenied):
            await finish(args, token, settings_b["choice"], caller=caller, access="list")
        for host in (other, service.SETTINGS_CALLER):
            with pytest.raises(ConnectionDenied):
                await finish(args, token, caller=host, access="list")
        assert calls == [("disk:/work", 0)] * 2
        original = draft["bindings"]
        draft["bindings"] = ({**original[0], "path": "disk:/work/B"},)
        with pytest.raises(ConnectionDenied):
            await finish(args, token, caller=caller, access="list")
        draft.update(bindings=original, revision="grant-3")
        with pytest.raises(ConnectionDenied):
            await finish(args, token, caller=caller, access="list")
        fresh = directory_rows(await choices(args, client, caller=caller))["A"]
        selected = await finish(args, fresh["choice"], caller=caller, access="list")
        assert selected.bindings == list(original)


async def test_task_picker_rejects_stale_pin_before_io_and_policy_restore_on_return(data, upstream):
    client, calls = upstream
    with actor(data) as args:
        caller, draft = await task_caller(args, "A")
        (binding,) = draft["bindings"]
        for invalid in (
            {**binding, "credential_pin": {"kind": "account", "digest": "0" * 64}},
            {**binding, "capability": "yandex_mail.headers.read"},
            {**binding, "resource_id": data.connections[1]},
            {**binding, "path": "disk:/elsewhere"},
        ):
            draft["bindings"] = (invalid,)
            with pytest.raises(ConnectionDenied):
                await choices(args, client, caller=caller)
        assert not calls
        draft["bindings"] = (binding,)
        a = directory_rows(await choices(args, client, caller=caller))["A"]
        settings_a = directory_rows(await choices(args, client))["A"]
        restricted = await service.edit_folder_choice(
            **args, browser="dialog-1", token=settings_a["choice"], restore=False
        )
        with pytest.raises(ConnectionDenied):
            await choices(args, client, caller=caller)
        assert len(calls) == 2
        await service.edit_folder_choice(
            **args, browser="dialog-1", token=restricted["restrictions"][0]["choice"], restore=True
        )
        with pytest.raises(FolderPolicyConflict):
            await finish(args, a["choice"], caller=caller, access="list")
        fresh = directory_rows(await choices(args, client, caller=caller))["A"]
        async with async_session_maker() as session, session.begin():
            await session.execute(
                update(WorkspaceConnection)
                .where(WorkspaceConnection.id == args["connection_id"])
                .values(account_key="replacement")
            )
        with pytest.raises(ConnectionDenied):
            await finish(args, fresh["choice"], caller=caller, access="list")
        with pytest.raises(ConnectionDenied):
            await choices(args, client, caller=caller)
        assert len(calls) == 3


async def test_task_picker_discards_late_provider_result_when_host_revision_changes(data):
    with actor(data) as args:
        caller, draft = await task_caller(args, "A")

        def respond(request):
            assert request.method == "GET" and request.url.params["path"] == "disk:/work"
            draft["revision"] = "grant-2"
            item = {"type": "dir", "path": "disk:/work/A", "name": "A"}
            return httpx.Response(
                200, json={"path": "disk:/work", "type": "dir", "_embedded": {"items": [item], "offset": 0}}
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(ConnectionDenied):
                await choices(args, client, caller=caller)
        assert draft["revision"] == "grant-2"
