"""Real callback, grant storage, read guards and policy edits. Synthetic SQL and HTTP boundaries."""

import base64
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet
from pydantic import SecretStr
from starlette.requests import Request

from app.admin.csrf import SESSION_ID_KEY, CSRFTokenManager
from app.core.config import settings
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.file_workspace import yandex_http
from app.integrations.file_workspace.policy import FileOperation
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.oauth.state import OAuthStateStore
from app.models import (
    ActionAuditEvent,
    Tenant,
    TenantUser,
    User,
    WorkspaceConnection,
    WorkspaceConnectionSecret,
    WorkspaceRole,
)
from app.models.managers import yandex_disk_grant as grants
from app.models.managers.workspace_connection_manager import _projection
from app.services.file_workspace import connections, folder_permissions, folder_picker, yandex_oauth, yandex_reader
from app.utils.crypto import decrypt_secret, encrypt_secret
from app.web.settings import cloud_folder_pick, yandex_folder_access, yandex_oauth_callback

BINDING = "yandex-browse:browser:2:1"
OWNER = dict(tenant_id=1, actor_id=2)
CSRF = CSRFTokenManager("fixture")
READ = "cloud_api:disk.read"
BOTH = READ + " cloud_api:disk.write"
CHOICES = (("/a", "list"), ("/b", "read"), ("/c", "read_write"), ("/d", "read_write"))


class Store:
    def __init__(self):
        self.rows = []
        self.secrets = {}
        self.audit = []
        self.role = "manager"

    @asynccontextmanager
    async def session(self):
        yield self

    @asynccontextmanager
    async def begin(self):
        yield

    async def execute(self, statement):
        assert statement._for_update_arg is not None
        model = statement.column_descriptions[0]["entity"]
        if model is WorkspaceConnection:
            params = statement.compile().params
            assert params["tenant_id_1"] == 1 and params["owner_user_id_1"] == 2
            value = self.rows[params["id_1"] - 1]
        else:
            value = {User: 2, Tenant: 1, TenantUser: NS(role_id=1), WorkspaceRole: self.role}[model]
        return NS(scalar_one_or_none=lambda: value)

    async def scalars(self, statement):
        assert statement._for_update_arg is not None
        model = statement.column_descriptions[0]["entity"]
        if model is WorkspaceConnection:
            return NS(all=lambda: self.rows)
        assert model is WorkspaceConnectionSecret
        return iter(self.secrets.values())

    async def get(self, model, key):
        assert model is WorkspaceConnectionSecret
        return self.secrets.get(key)

    def add(self, row):
        if isinstance(row, WorkspaceConnection):
            row.id = len(self.rows) + 1
            self.rows.append(row)
        elif isinstance(row, WorkspaceConnectionSecret):
            self.secrets[row.connection_id] = row
        else:
            assert isinstance(row, ActionAuditEvent)
            self.audit.append(row.action)

    async def flush(self):
        pass

    def secret(self, key):
        return decrypt_secret(self.secrets[key].secret_encrypted)


@pytest.fixture
def disk(monkeypatch):
    store = Store()
    for module in (connections, folder_permissions, yandex_oauth, yandex_reader):
        monkeypatch.setattr(module, "async_session_maker", store.session)
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "client")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_ID", "write-client")
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr("write-synthetic"))
    monkeypatch.setattr(yandex_oauth, "oauth_state_store", OAuthStateStore())
    monkeypatch.setattr(folder_picker, "_pending", {})
    state = NS(store=store, now=1000, scope=BOTH, uid="42", client="client", failure=None, reads=[], codes=[])
    state.refreshes = []
    state.write_client = "write-client"
    monkeypatch.setattr(grants, "time", lambda: state.now)

    async def request_once(protocol, wire, opener, limit, **kwargs):
        line = wire.splitlines()[0]
        auth = next(header.split(b": ", 1)[1] for header in wire.splitlines() if header.startswith(b"Authorization:"))
        if opener is yandex_http.open_yandex_oauth_tls:
            assert line == b"POST /token HTTP/1.1" and auth.startswith(b"Basic ")
            fields = parse_qs(wire.split(b"\r\n\r\n")[1].decode())
            if "refresh_token" in fields:
                assert fields["refresh_token"] == ["refresh-rotated" if state.refreshes else "refresh-write"]
                state.refreshes.extend(fields["refresh_token"])
                token = "rotated"
            else:
                state.codes.append(fields)
                token = "write" if "read and write" in fields["device_name"][0] else "limited"
            pair = b"client:synthetic" if token == "limited" else b"write-client:write-synthetic"
            assert auth == b"Basic " + base64.b64encode(pair)
            payload = dict(access_token=token, expires_in=400, refresh_token="refresh-" + token)
            if state.scope is not None:
                payload["scope"] = state.scope
        elif opener is yandex_http.open_yandex_id_tls:
            assert line == b"GET /info?format=json HTTP/1.1" and b"Host: login.yandex.ru" in wire
            assert auth in {b"OAuth original", b"OAuth write", b"OAuth limited"}
            write = auth == b"OAuth write"
            payload = dict(
                id=state.uid if write else "42",
                client_id=state.write_client if write else state.client,
                psuid="client-specific-write" if write else "client-specific-read",
            )
        else:
            assert opener is yandex_http.open_yandex_tls and line.startswith(b"GET /v1/disk/resources?")
            path = parse_qs(urlsplit(line.split()[1].decode()).query)["path"][0]
            state.reads.append((path, auth))
            if path == state.failure:
                return yandex_http._Response(404, b"")
            payload = {"type": "dir", "path": path}
        return yandex_http._Response(200, json.dumps(payload).encode())

    monkeypatch.setattr(yandex_http, "_request_once", request_once)
    with tenant_scope(1), permission_scope(NS(id=2, is_active=True)):
        yield state
    for key in list(folder_picker._pending):
        folder_picker.discard(key)


def request(fields=None, query="", browser="browser"):
    async def receive():
        return dict(type="http.request", body=urlencode(fields).encode())

    return Request(
        dict(
            type="http",
            method="POST" if fields else "GET",
            path="/web/settings",
            query_string=query.encode(),
            headers=[(b"content-type", b"application/x-www-form-urlencoded")],
            app=NS(state=NS(csrf_manager=CSRF)),
            session={SESSION_ID_KEY: browser},
            state={"web_user": NS(id=2, is_active=True), "tenant_id": 1},
        ),
        receive,
    )


def consent(response, scope):
    assert response.status_code == 200 and response.headers["referrer-policy"] == "no-referrer"
    assert "form-action 'self'" in response.headers["content-security-policy"]
    doc = BeautifulSoup(response.body.decode(), "html.parser")
    link = urlsplit(doc.select_one("a[rel=noreferrer]")["href"])
    assert link.netloc == "oauth.yandex.ru" and link.path == "/authorize"
    params = parse_qs(link.query)
    assert params["client_id"] == ["write-client" if scope == BOTH else "client"]
    assert params["scope"] == [scope] and "optional_scope" not in params
    assert params["force_confirm"] == ["yes"] and "code_challenge" in params
    assert "original" not in str(doc) and "редактирование документов" in doc.get_text()
    return params


async def batch():
    grant = grants.make_grant(dict(access_token="original", expires_in=400), "client")
    pending = folder_picker.PendingFolder(
        BINDING, "yandex_disk", "original", datetime.now(timezone.utc) + timedelta(minutes=5), disk_grant=grant
    )
    choices = json.dumps([dict(path=path, access=access) for path, access in CHOICES])
    fields = dict(
        choices=choices,
        action="save",
        handle=folder_picker.issue(pending),
        folder="/",
        offset=0,
        _csrf=CSRF.generate_token(session_id=BINDING),
    )
    assert (await cloud_folder_pick(request({**fields, "_csrf": "bad"}))).status_code == 403
    result = consent(await cloud_folder_pick(request(fields)), BOTH)
    assert (await cloud_folder_pick(request(fields))).status_code == 303
    return result


async def callback(params, expected="обновлён", query="code=one", browser="browser"):
    req = request(query=f"state={params['state'][0]}&{query}", browser=browser)
    response = await yandex_oauth_callback(req)
    assert response.status_code == 303 and expected in req.session["_flashes"][-1]["text"]
    assert "refresh-" not in str(req.session)


async def test_mixed_grants_are_isolated_and_renew_together(disk):
    params = await batch()
    assert not disk.store.rows and not disk.codes
    await callback(params)
    await callback(params, "истёк")
    assert len(disk.codes) == 1 and disk.codes[0]["device_id"] == params["device_id"]
    store = disk.store
    assert [_projection(row, include_yandex_folder=True)["root_access"] for row in store.rows] == [
        item[1] for item in CHOICES
    ]
    assert [grants.write_granted(store.secret(i)) for i in range(1, 5)] == [False, False, True, True]
    assert sorted(disk.reads) == [
        ("disk:" + path, b"OAuth write" if access == "read_write" else b"OAuth original") for path, access in CHOICES
    ]
    disk.now += 301
    disk.scope = None
    await yandex_reader.list_owned_folder(**OWNER, connection_id=3)
    assert disk.reads[-1] == ("disk:/c", b"OAuth rotated")
    assert store.secret(3) == store.secret(4) and grants.write_granted(store.secret(3))
    assert grants.access_token(store.secret(1)) == grants.access_token(store.secret(2)) == "original"
    disk.now += 301
    disk.scope = READ
    with pytest.raises(MetadataError, match="reauthorization_required"):
        await yandex_reader.list_owned_folder(**OWNER, connection_id=4)
    assert disk.refreshes == ["refresh-write", "refresh-rotated"]
    assert [row.state for row in store.rows] == ["verified", "verified", "reauth", "reauth"]


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("scope", READ, "не подтвердил"),
        ("scope", BOTH + " login:info", "не подтвердил"),
        ("scope", "cloud_api:disk.write", "право чтения"),
        ("uid", "78", "другой аккаунт"),
        ("client", "foreign", "Не удалось"),
        ("write_client", "client", "Не удалось"),
        ("failure", "disk:/d", "Не удалось"),
    ],
)
async def test_abort_entire_batch_before_storage(disk, field, value, error):
    setattr(disk, field, value)
    params = await batch()
    await callback(params, error)
    assert not disk.store.rows
    if field != "failure":
        assert not disk.reads


async def test_cancellation_cross_session_and_permission_loss(disk):
    await callback(await batch(), "отменено", query="error=access_denied")
    await callback(await batch(), "истёк", browser="other")
    params = await batch()
    disk.store.role = None
    await callback(params, "недоступно")
    assert not disk.codes and not disk.store.rows


async def root_change(store, value):
    revision = folder_permissions.policy_view(store.rows[0])["revision"]
    fields = dict(_csrf=CSRF.generate_token(session_id=BINDING), access=value, revision=revision)
    return consent(await yandex_folder_access(request(fields), 1), BOTH if value == "read_write" else READ)


async def test_existing_root_consent_preserves_nested_denial_and_task_gate(disk):
    store = disk.store
    await connections.create_yandex_connection(
        **OWNER, label="work", root="/a", oauth_token="original", folder_verified=True
    )
    row = store.rows[0]
    row.config["file_policy"]["restrictions"] = [dict(path="/a/private", deny=["list", "read"])]
    before = await root_change(store, "read_write")
    assert not grants.write_granted(store.secret(1))
    disk.scope = None
    await callback(before)
    assert grants.write_granted(store.secret(1)) and len(store.rows) == 1
    policy = yandex_reader._stored_policy(row.config)
    assert policy.permits("/a", FileOperation.READ) and not policy.permits("/a/private", FileOperation.LIST)
    assert all(
        not policy.permits("/a", operation)
        for operation in (FileOperation.CREATE, FileOperation.MODIFY, FileOperation.DELETE)
    )
    after = await root_change(store, "list")
    assert before["device_id"] != after["device_id"]
    await callback(after)
    assert grants.access_token(store.secret(1)) == "limited" and not grants.write_granted(store.secret(1))
    assert not folder_permissions.policy_view(row)["read_allowed"]
    assert store.audit == ["files.policy_update", "files.policy_update"]


@pytest.mark.parametrize("stale", ["secret", "policy", "disabled", "account"])
async def test_stale_mount_cannot_replace_grant(disk, stale):
    store = disk.store
    await connections.create_yandex_connection(
        **OWNER, label="work", root="/a", oauth_token="original", folder_verified=True
    )
    change = await root_change(store, "read_write")
    error = "изменилось"
    if stale == "secret":
        store.secrets[1].secret_encrypted = encrypt_secret("other")
    if stale == "policy":
        store.rows[0].config["file_policy"]["epoch"] = "a" * 32
    if stale == "disabled":
        store.rows[0].is_active = False
        error = "недоступно"
    if stale == "account":
        disk.uid = "33"
        error = "другой аккаунт"
    await callback(change, error)
    assert not store.audit and not grants.write_granted(store.secret(1)) and not disk.reads


async def test_direct_write_selection_cannot_reuse_a_read_grant(disk):
    with pytest.raises(connections.FolderConnectionInputError, match="missing_write_consent"):
        await connections.create_yandex_connections(
            **OWNER, folders=list(CHOICES), oauth_token="original", disk_grant=None
        )
    assert not disk.store.rows


async def test_no_write_registration_refuses_consent_before_provider_or_picker(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "client")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("synthetic"))
    store = Store()
    monkeypatch.setattr(yandex_oauth, "async_session_maker", store.session)
    change = folder_picker.PendingFolder(
        BINDING, "yandex_disk", "original", datetime.now(timezone.utc) + timedelta(minutes=5), choices=CHOICES
    )
    with tenant_scope(1), permission_scope(NS(id=2, is_active=True)):
        with pytest.raises(yandex_oauth.YandexOAuthError, match="write_not_configured"):
            await yandex_oauth.start_yandex_oauth(**OWNER, session_id="browser", change=change)
    assert not store.rows


@pytest.mark.parametrize(
    "client,secret", [("", "unused"), ("client", "unused"), (" CLIENT ", "unused"), ("write-client", "")]
)
async def test_partial_or_shared_write_client_never_falls_back_to_read(disk, monkeypatch, client, secret):
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_ID", client)
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr(secret))
    assert not yandex_oauth.write_configured()
    assert yandex_oauth.oauth_configured()
    url = await yandex_oauth.start_yandex_oauth(**OWNER, session_id="browser")
    params = parse_qs(urlsplit(url).query)
    assert params["client_id"] == ["client"] and params["scope"] == [READ]
    with pytest.raises(MetadataError, match="unexpected_client"):
        grants.make_grant({"access_token": "synthetic", "expires_in": 300}, "client", write=True)
    assert not disk.codes


async def test_changed_write_registration_denies_callback_and_renewal(disk, monkeypatch):
    params = await batch()
    with monkeypatch.context() as patch:
        patch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_ID", "replacement")
        await callback(params, "истёк")
    assert not disk.codes and not disk.store.rows
    await callback(await batch())
    disk.now += 301
    monkeypatch.setattr(settings, "YANDEX_DISK_WRITE_CLIENT_SECRET", SecretStr(""))
    with pytest.raises(MetadataError, match="reauthorization_required"):
        await yandex_reader.list_owned_folder(**OWNER, connection_id=3)
    assert not disk.refreshes


def test_optional_write_pair_defaults_and_secret_exclusion():
    from app.core.config import Settings

    client = Settings(_env_file=None, YANDEX_DISK_WRITE_CLIENT_SECRET="write-secret-fixture")
    assert "write-secret-fixture" not in str(client.safe_dict()) + repr(client) + str(client.model_dump())
    assert not Settings.model_fields["YANDEX_DISK_WRITE_CLIENT_ID"].default
    assert not Settings.model_fields["YANDEX_DISK_WRITE_CLIENT_SECRET"].default.get_secret_value()
