"""Offline Drive custody, folder ancestry and web action authorization."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from itsdangerous import TimestampSigner
from pydantic import SecretStr

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.integrations.google_drive import api, connection
from app.models.integrations.connection import WorkspaceConnection, WorkspaceConnectionSecret
from app.web import google_drive

__source_only__ = True

_SCOPE = {"tenant_id": 7, "actor_id": 101}
_BROWSER = {**_SCOPE, "browser_session_id": "fixture-session"}
_PREFIX = "/settings/oauth/google_drive"


@pytest.fixture
def slot(monkeypatch):
    inventory = SimpleNamespace(row=None, secret=None)
    monkeypatch.setattr(connection.settings, "PUBLIC_BASE_URL", "https://fixture.test")
    monkeypatch.setattr(connection.settings, "GOOGLE_DRIVE_CLIENT_ID", "fixture-drive-app")
    monkeypatch.setattr(connection.settings, "GOOGLE_DRIVE_CLIENT_SECRET", SecretStr("fixture-drive-secret"))
    monkeypatch.setattr(connection.settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(connection.settings, "USER_SERVICE_PLANS_ENABLED", False)

    class Database:
        @asynccontextmanager
        async def begin(self):
            yield

        async def execute(self, query):
            params = list(query.compile().params.values())
            assert params == [7, 101, "google_drive", "oauth2", "my_drive"]
            return SimpleNamespace(scalar_one_or_none=lambda: inventory.row)

        async def get(self, model, key):
            assert model is WorkspaceConnectionSecret and key == 45
            return inventory.secret

        async def flush(self):
            pass

        def add(self, row):
            if isinstance(row, WorkspaceConnection):
                inventory.row = row
                row.id = 45
            else:
                assert isinstance(row, WorkspaceConnectionSecret) and row.connection_id == 45
                inventory.secret = row

    @asynccontextmanager
    async def session():
        yield Database()

    monkeypatch.setattr(connection, "async_session_maker", session)
    monkeypatch.setattr(connection, "_authorize", AsyncMock())
    monkeypatch.setattr(connection, "provider_allowed", AsyncMock(return_value=True))
    profile = AsyncMock(return_value="myRoot")
    metadata = SimpleNamespace(
        root=profile,
        selected_folder=AsyncMock(side_effect=lambda root_id, folder_id: {"id": folder_id, "path": []}),
        files=AsyncMock(return_value={"files": [{"id": "fictionalFile", "name": "notes.txt"}], "next_page_token": ""}),
        read_text=AsyncMock(return_value={"name": "notes.txt", "text": "synthetic"}),
        prepare_create=AsyncMock(return_value="fixtureGeneratedId"),
        create_text=AsyncMock(return_value={"id": "fixtureGeneratedId", "name": "write.txt"}),
    )
    monkeypatch.setattr(connection, "DriveMetadata", lambda token: metadata)
    token = AsyncMock(
        return_value=(
            200,
            {
                "scope": api.SCOPE,
                "access_token": "fixture-access",
                "refresh_token": "fixture-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )
    )
    monkeypatch.setattr(connection, "_token_request", token)
    return SimpleNamespace(
        client=connection.GoogleDriveConnection(), inventory=inventory, token=token, root=profile, metadata=metadata
    )


async def _start(slot):
    url = urlsplit(await slot.client.start(**_BROWSER))
    query = parse_qs(url.query)
    assert url.hostname == "accounts.google.com"
    assert query["redirect_uri"] == ["https://fixture.test/settings/oauth/google_drive/callback"]
    assert query["scope"] == [api.SCOPE]
    assert query["include_granted_scopes"] == ["false"]
    assert query["access_type"] == ["offline"]
    assert query["code_challenge_method"] == ["S256"]
    return query["state"][0]


@pytest.mark.asyncio
async def test_drive_oauth_visibility_state_and_custody(slot, monkeypatch):
    state = await _start(slot)
    with pytest.raises(api.DriveError, match="^oauth_state_invalid$"):
        await slot.client.callback(**{**_BROWSER, "browser_session_id": "other"}, state=state, code="fixture-code")
    with pytest.raises(api.DriveError, match="^oauth_state_invalid$"):
        await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    slot.token.assert_not_called()

    connection.provider_allowed.return_value = False
    with pytest.raises(api.DriveError, match="^connection_denied$"):
        await slot.client.start(**_BROWSER)
    connection.provider_allowed.return_value = True

    state = await _start(slot)
    await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    row, secret = slot.inventory.row, slot.inventory.secret
    assert (row.tenant_id, row.owner_user_id, row.config["root_id"]) == (7, 101, "myRoot")
    assert "fixture-access" not in repr(row.config) and "fixture-refresh" not in secret.secret_encrypted
    assert connection.decode_secret_bundle(secret.secret_encrypted)["refresh_token"] == "fixture-refresh"
    assert slot.token.await_args.args[0]["code_verifier"]
    revision = row.config["grant_revision"]
    assert await slot.client.summary(**_SCOPE) == {
        "connected": True,
        "reauth": False,
        "selected_folders": [],
        "revision": revision,
        "grant_access": "list",
    }
    with pytest.raises(api.DriveError, match="^oauth_stale_grant$"):
        await slot.client.disconnect(**_SCOPE, revision="previous")
    assert row.is_active

    reconnect = await _start(slot)
    monkeypatch.setattr(connection.settings, "GOOGLE_DRIVE_CLIENT_ID", "")
    assert await slot.client.disconnect(**_SCOPE, revision=revision) == {}
    assert not row.is_active and secret.secret_encrypted == "" and "root_id" not in row.config
    monkeypatch.setattr(connection.settings, "GOOGLE_DRIVE_CLIENT_ID", "fixture-drive-app")
    with pytest.raises(api.DriveError, match="^oauth_state_invalid$"):
        await slot.client.callback(**_BROWSER, state=reconnect, code="fixture-code")


@pytest.mark.asyncio
async def test_refresh_rejects_broader_scope_without_reading_google_drive(slot):
    await slot.client.callback(**_BROWSER, state=await _start(slot), code="fixture-code")
    secret = slot.inventory.secret
    secret.secret_encrypted = connection.encode_secret_bundle(
        access_token="expired-access",
        refresh_token="fixture-refresh",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        scope=api.SCOPE,
        client_id="fixture-drive-app",
    )
    slot.root.reset_mock()
    slot.token.return_value[1]["scope"] = api.SCOPE + " https://www.googleapis.com/auth/drive"
    with pytest.raises(api.DriveError, match="^oauth_scope_mismatch$"):
        await slot.client.browse(**_SCOPE, revision=slot.inventory.row.config["grant_revision"])
    slot.root.assert_not_called()
    assert slot.inventory.row.state == "reauth" and not secret.secret_encrypted


async def _selected_fixture(slot, folder_id="fictionalFolder"):
    await slot.client.callback(**_BROWSER, state=await _start(slot), code="fixture-code")
    result = await slot.client.select(
        **_SCOPE, revision=slot.inventory.row.config["grant_revision"], folder_id=folder_id
    )
    return {**_SCOPE, "revision": result["revision"], "folder_id": folder_id}


async def _escalation(slot, context, access, expected_scope):
    url = await slot.client.start(**context, browser_session_id="fixture-session", access=access)
    query = parse_qs(urlsplit(url).query)
    assert query["scope"] == [expected_scope]
    return query["state"][0]


@pytest.mark.asyncio
async def test_drive_folder_read_scope_and_stale_escalation(slot):
    folder = await _selected_fixture(slot)
    assert await slot.client.files(**folder) == slot.metadata.files.return_value
    slot.metadata.files.assert_awaited_once_with("myRoot", folder["folder_id"], "")
    with pytest.raises(api.DriveError, match="^drive_access_denied$"):
        await slot.client.read(**folder, file_id="fictionalFile")
    with pytest.raises(api.DriveError, match="^drive_invalid_folder$"):
        await slot.client.read(**{**folder, "folder_id": "otherFolder"}, file_id="fictionalFile")
    slot.metadata.read_text.assert_not_called()

    readonly = "https://www.googleapis.com/auth/drive.readonly"
    state = await _escalation(slot, folder, "read", readonly)
    slot.token.return_value[1]["scope"] = f"{readonly} https://www.googleapis.com/auth/drive"
    with pytest.raises(api.DriveError, match="^oauth_scope_mismatch$"):
        await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    assert (await slot.client.summary(**_SCOPE))["grant_access"] == "list"

    state = await _escalation(slot, folder, "read", readonly)
    slot.token.return_value[1]["scope"] = readonly
    slot.root.return_value = "foreignRoot"
    with pytest.raises(api.DriveError, match="^oauth_account_mismatch$"):
        await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    slot.root.return_value = "myRoot"

    state = await _escalation(slot, folder, "read", readonly)
    await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    summary = await slot.client.summary(**_SCOPE)
    assert summary["grant_access"] == "read" and summary["selected_folders"][0]["access"] == "read"
    with pytest.raises(api.DriveError, match="^oauth_stale_grant$"):
        await slot.client.read(**folder, file_id="fictionalFile")
    folder["revision"] = summary["revision"]
    assert await slot.client.read(**folder, file_id="fictionalFile") == slot.metadata.read_text.return_value
    slot.metadata.read_text.assert_awaited_once_with("myRoot", folder["folder_id"], "fictionalFile")

    state = await _escalation(slot, folder, "read_write", f"{readonly} https://www.googleapis.com/auth/drive.file")
    token_calls = slot.token.await_count
    update = await slot.client.access(**folder, access="list")
    assert update["selected_folders"][0]["access"] == "list"
    with pytest.raises(api.DriveError, match="^oauth_state_invalid$"):
        await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    assert slot.token.await_count == token_calls
    with pytest.raises(api.DriveError, match="^drive_access_denied$"):
        await slot.client.read(**{**folder, "revision": update["revision"]}, file_id="fictionalFile")


@pytest.mark.asyncio
async def test_drive_create_binds_confirmation_expiry_and_generated_id_on_replay(slot, monkeypatch):
    folder = await _selected_fixture(slot)
    readonly = "https://www.googleapis.com/auth/drive.readonly"
    file_scope = "https://www.googleapis.com/auth/drive.file"
    state = await _escalation(slot, folder, "read_write", f"{readonly} {file_scope}")
    slot.token.return_value[1]["scope"] = f"{file_scope} {readonly}"
    await slot.client.callback(**_BROWSER, state=state, code="fixture-code")
    summary = await slot.client.summary(**_SCOPE)
    folder["revision"] = summary["revision"]
    draft = {**folder, "browser_session_id": "fixture-session", "name": "write.txt", "text": "synthetic notes"}
    now = 10_000
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda signer: now)
    preview = await slot.client.prepare_create(**draft)
    slot.metadata.prepare_create.assert_awaited_once_with("myRoot", folder["folder_id"], "write.txt", "synthetic notes")
    slot.metadata.create_text.assert_not_called()
    for modified in ({"text": "modified"}, {"name": "other.txt"}, {"browser_session_id": "foreign"}):
        with pytest.raises(api.DriveError, match="^drive_confirmation_required$"):
            await slot.client.create(**{**draft, **modified}, confirmation=preview["confirmation"])
    slot.metadata.create_text.assert_not_called()
    assert await slot.client.create(**draft, confirmation=preview["confirmation"]) == (
        slot.metadata.create_text.return_value
    )
    slot.metadata.create_text.side_effect = api.DriveError("drive_name_conflict")
    with pytest.raises(api.DriveError, match="^drive_name_conflict$"):
        await slot.client.create(**draft, confirmation=preview["confirmation"])
    slot.metadata.create_text.assert_awaited_with(
        "myRoot", folder["folder_id"], "write.txt", "synthetic notes", "fixtureGeneratedId"
    )
    now += 301
    with pytest.raises(api.DriveError, match="^drive_confirmation_required$"):
        await slot.client.create(**draft, confirmation=preview["confirmation"])
    assert slot.metadata.create_text.await_count == 2


def _folder(folder_id, parent, **fields):
    return {
        "id": folder_id,
        "name": folder_id,
        "parents": [parent],
        "mimeType": "application/vnd.google-apps.folder",
        "trashed": False,
        **fields,
    }


@pytest.mark.asyncio
async def test_drive_metadata_checks_ancestors_and_lists_folders_only(monkeypatch):
    original = httpx.AsyncClient
    seen = []

    def respond(request):
        assert request.method == "GET" and request.url.host == "www.googleapis.com"
        assert request.headers["authorization"] == "Bearer fixture-access"
        assert "alt" not in request.url.params
        seen.append(request.url.path)
        name = request.url.path.rsplit("/", 1)[1]
        if name == "files":
            assert request.url.params["q"] == (
                "'myRoot' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            assert request.url.params["pageToken"] == "next"
            return httpx.Response(200, json={"files": [_folder("outer", "myRoot")]})
        payload = {
            "outer": _folder("outer", "myRoot"),
            "inner": _folder("inner", "outer"),
            "shared": _folder("shared", "myRoot", driveId="sharedDrive"),
            "foreign": _folder("foreign", "foreignRoot"),
            "foreignRoot": {**_folder("foreignRoot", ""), "parents": []},
        }[name]
        return httpx.Response(200, json=payload)

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return original(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(api.httpx, "AsyncClient", client)
    assert await api.DriveMetadata("fixture-access").browse("myRoot", "", "next") == {
        "root_id": "myRoot",
        "folders": [{"id": "outer", "name": "outer"}],
        "next_page_token": "",
    }
    folder = await api.DriveMetadata("fixture-access").selected_folder("myRoot", "inner")
    assert folder["path"] == [{"id": "outer", "name": "outer"}, {"id": "inner", "name": "inner"}]
    for candidate in ("shared", "foreign", "../foreign"):
        with pytest.raises(api.DriveError, match="^drive_invalid_folder$"):
            await api.DriveMetadata("fixture-access").selected_folder("myRoot", candidate)
    assert seen == [
        f"/drive/v3/files{suffix}" for suffix in ("", "/inner", "/outer", "/shared", "/foreign", "/foreignRoot")
    ]


@pytest.mark.asyncio
async def test_web_select_requires_csrf_scoped_identity_membership_and_role(monkeypatch):
    app = FastAPI()
    app.include_router(google_drive.router)
    app.state.csrf_manager = CSRFTokenManager("fixture-csrf-key")
    state = {"member": True, "can_view": True}
    result = {"selected_folders": [{"id": "fixtureFolder", "name": "Fixtures"}]}
    operation = AsyncMock(return_value=result)
    monkeypatch.setattr(google_drive, "google_drive_connection", SimpleNamespace(select=operation))

    @app.middleware("http")
    async def fictional_context(request, call_next):
        request.scope["session"] = {SESSION_ID_KEY: "fixture-session"}
        request.state.tenant_id = 7
        request.state.tenant = SimpleNamespace(id=7, is_active=True)
        request.state.web_user = SimpleNamespace(id=101, is_active=True)
        request.state.memberships = [
            SimpleNamespace(user_id=101, tenant_id=7, is_active=state["member"], channel="web")
        ]
        request.state.web_perms = SimpleNamespace(can=lambda model, action: action != "view" or state["can_view"])
        return await call_next(request)

    data = {
        "_csrf": app.state.csrf_manager.generate_token(session_id="fixture-session"),
        "tenant_id": "7",
        "actor_id": "101",
        "folder_id": "fixtureFolder",
        "revision": "current",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.test") as client:
        for bad in ({"actor_id": "102"}, {"tenant_id": "8"}, {"_csrf": "fake"}, {"name": "untrusted"}):
            assert (await client.post(_PREFIX + "/select", data={**data, **bad})).status_code == 403
        assert (
            await client.post(
                _PREFIX + "/select",
                content=urlencode([*data.items(), ("folder_id", "other")]),
                headers={"content-type": "application/x-www-form-urlencoded"},
            )
        ).status_code == 403
        for key in ("member", "can_view"):
            state[key] = False
            assert (await client.post(_PREFIX + "/select", data=data)).status_code == 403
            state[key] = True
        operation.assert_not_called()
        reply = await client.post(_PREFIX + "/select", data=data)
        assert (
            reply.status_code == 200
            and reply.json() == result
            and reply.headers["cache-control"] == "private, no-store"
        )
        operation.assert_awaited_once_with(**_SCOPE, folder_id="fixtureFolder", revision="current")


@pytest.mark.asyncio
async def test_expired_web_session_does_not_forward_drive_oauth_secrets(monkeypatch):
    from app.web.middleware import TenantUIMiddleware

    monkeypatch.setattr(TenantUIMiddleware, "_resolve_user", AsyncMock(return_value=None))
    app = FastAPI()
    app.add_middleware(TenantUIMiddleware)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.test") as client:
        for prefix in ("", "/web"):
            reply = await client.get(
                prefix + _PREFIX + "/callback", params={"code": "fixture-code", "state": "fixture-state"}
            )
            assert reply.status_code == 401
            assert "location" not in reply.headers
            assert reply.headers["referrer-policy"] == "no-referrer"
            assert "fixture-code" not in reply.text and "fixture-state" not in reply.text
