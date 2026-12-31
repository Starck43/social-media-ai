"""No database or network. Exercise the actual one-shot HTTP wire and command boundary."""

import json
from hashlib import sha256
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.integrations.file_workspace.yandex_create import YandexCreateClient
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.disk_create import DiskCreateRequest, _folder_choices
from app.services.file_workspace.queued_actions import (
    FileWorkspaceMutationDisabledError,
    disk_create,
    validate_file_workspace_action_payload,
)
from app.services.task_run_effect_preview import disk_create_confirmation

API = "cloud-api.yandex.net"
HOST = "uploader13.dst.yandex.net"
TICKET = {"method": "PUT", "templated": False, "href": f"https://{HOST}/upload-target/opaque?part=private"}
PATH = "disk:/Папка/отчёт.txt"
PAYLOAD = b"synthetic"
TOKEN = "synthetic-test"


class Wire:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    async def open(self, host):
        status, body = next(self.responses)
        self.host = host
        self.closed = False
        raw = json.dumps(body).encode()
        self.response = f"HTTP/1.1 {status} Response\r\nContent-Length: {len(raw)}\r\n\r\n".encode() + raw
        return self, self

    def write(self, wire):
        first, rest = wire.split(b"\r\n", 1)
        headers, body = rest.split(b"\r\n\r\n", 1)
        method, path, version = first.decode().split()
        assert version == "HTTP/1.1"
        assert b"host: " + self.host.encode() in headers.lower()
        if self.host == API:
            assert method == "GET" and not body and b"Authorization: OAuth synthetic-test" in headers
            assert parse_qs(urlsplit(path).query)["path"] == [PATH]
        else:
            assert (self.host, method, path, body) == (HOST, "PUT", "/upload-target/opaque?part=private", PAYLOAD)
            assert TOKEN.encode() not in wire and all(
                x not in headers.lower() for x in (b"authorization", b"cookie", b"referer")
            )
        self.calls.append((method, path))

    async def drain(self):
        pass

    async def read(self, size):
        data, self.response = self.response[:size], self.response[size:]
        return data

    def close(self):
        self.closed = True

    async def wait_closed(self):
        assert self.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected",
    [(201, "created"), (202, "pending"), (409, "conflict"), (412, "unknown"), (302, "unknown"), (500, "unknown")],
)
async def test_one_ticket_one_put_no_redirect_or_retry(status, expected):
    wire = Wire((200, TICKET), (status, {}))

    async def check():
        [(method, path)] = wire.calls
        assert method == "GET" and urlsplit(path).path == "/v1/disk/resources/upload"
        assert parse_qs(urlsplit(path).query) == {"path": [PATH], "overwrite": ["false"]}
        wire.calls.append(("guard", ""))

    result = await YandexCreateClient(_opener=wire.open).create(TOKEN, PATH, PAYLOAD, before_put=check)
    assert result == expected and [item[0] for item in wire.calls] == ["GET", "guard", "PUT"]
    assert wire.closed


async def _never():
    pytest.fail("Unexpected dispatch")


@pytest.mark.asyncio
async def test_ticket_conflict_and_late_revocation():
    wire = Wire((409, {}), (200, TICKET), (201, {}))
    client = YandexCreateClient(_opener=wire.open)
    assert await client.create(TOKEN, PATH, PAYLOAD, before_put=_never) == "conflict"

    async def revoked():
        raise PermissionError("revoked")

    with pytest.raises(PermissionError, match="revoked"):
        await client.create(TOKEN, PATH, PAYLOAD, before_put=revoked)
    assert [item[0] for item in wire.calls] == ["GET", "GET"]
    assert wire.host == HOST and wire.closed


@pytest.mark.parametrize(
    "change",
    [
        {"method": "POST"},
        {"templated": True},
        {"href": None},
        *(
            {"href": url}
            for url in (
                f"http://{HOST}/upload-target/key",
                f"https://user@{HOST}/upload-target/key",
                f"https://{HOST}.invalid/upload-target/key",
                f"https://{HOST}:444/upload-target/key",
                f"https://{HOST}/upload-target/..",
                f"https://{HOST}/upload-target/%2e",
                f"https://{HOST}/upload-target/key#private",
                f"https://{HOST}/other",
            )
        ),
    ],
)
@pytest.mark.asyncio
async def test_untrusted_ticket_cannot_receive_body(change):
    wire = Wire((200, {**TICKET, **change}))
    with pytest.raises(MetadataError, match="^disk_create_unavailable$"):
        await YandexCreateClient(_opener=wire.open).create(TOKEN, PATH, PAYLOAD, before_put=_never)
    assert len(wire.calls) == 1 and wire.closed


@pytest.mark.asyncio
async def test_recovery_only_accepts_matching_file_at_exact_path():
    data = dict(
        path=PATH, type="file", resource_id="sample", revision=3, size=len(PAYLOAD), sha256=sha256(PAYLOAD).hexdigest()
    )
    wire = Wire((200, data), (200, dict(data, size=5)), (200, dict(data, path=PATH + "x")), (404, {}))
    client = YandexCreateClient(_opener=wire.open)
    assert await client.matches(TOKEN, PATH, PAYLOAD)
    assert not await client.matches(TOKEN, PATH, PAYLOAD)
    for _ in range(2):
        with pytest.raises(MetadataError):
            await client.matches(TOKEN, PATH, PAYLOAD)
    assert all(method == "GET" and "/upload" not in path for method, path in wire.calls)


@pytest.mark.parametrize(
    "name",
    [
        "../hidden.txt",
        "/x.txt",
        "a/b.txt",
        "a\\b.txt",
        "a%2fb.txt",
        "x\r.txt",
        "x\u202e.txt",
        "a.doc",
        "x.txt ",
        "a" * 256 + ".txt",
    ],
)
def test_ambiguous_or_nested_name_denied(name):
    with pytest.raises(ValueError, match="disk_create_invalid"):
        DiskCreateRequest(1, 1, 1, name, "text").payload()


@pytest.mark.asyncio
async def test_registered_commands_are_disabled_and_queue_remains_read_only():
    request = DiskCreateRequest(1, 1, 1, "one.txt", "private")
    assert "private" not in repr(request)
    for operation in (disk_create.preview, disk_create.reconcile):
        with pytest.raises(PermissionError, match="disk_create_disabled"):
            await operation(request)
    with pytest.raises(PermissionError, match="disk_create_disabled"):
        await disk_create.confirm(request, approved=True, confirmation="forged")
    with pytest.raises(FileWorkspaceMutationDisabledError):
        validate_file_workspace_action_payload({"action": "create"})


def test_confirmation_rejects_drift_and_tampering():
    confirmation = disk_create_confirmation("a" * 64)
    disk_create_confirmation("a" * 64, supplied=confirmation)
    for digest, supplied in [("b" * 64, confirmation), ("a" * 64, confirmation + "x")]:
        with pytest.raises(PermissionError, match="disk_create_preview_required"):
            disk_create_confirmation(digest, supplied=supplied)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix",
    [f"key-{TOKEN}", "key-%73ynthetic-test", f"key?part={TOKEN}", "key?part=synthetic%2Dtest"],
)
async def test_echoed_oauth_token_never_opens_uploader(suffix):
    ticket = {**TICKET, "href": f"https://{HOST}/upload-target/{suffix}"}
    wire = Wire((200, ticket))
    opened = []

    async def open_api_only(host):
        opened.append(host)
        assert host == API
        return await wire.open(host)

    async def check():
        pass

    with pytest.raises(MetadataError, match="^disk_create_unavailable$"):
        await YandexCreateClient(_opener=open_api_only).create(TOKEN, PATH, PAYLOAD, before_put=check)
    assert opened == [API] and wire.closed


@pytest.mark.asyncio
async def test_grant_expiring_during_uploader_open_closes_socket_without_put():
    wire = Wire((200, TICKET), (201, {}))
    expired = False

    async def open_and_expire(host):
        nonlocal expired
        connection = await wire.open(host)
        if host == HOST:
            expired = True
        return connection

    async def check():
        if expired:
            raise PermissionError("expired")

    with pytest.raises(PermissionError, match="expired"):
        await YandexCreateClient(_opener=open_and_expire).create(TOKEN, PATH, PAYLOAD, before_put=check)
    assert expired and wire.closed
    assert [method for method, _ in wire.calls] == ["GET"]


@pytest.mark.asyncio
async def test_hidden_disk_provider_stops_before_saved_folder_query():
    class Session:
        async def execute(self, statement):
            table = statement.get_final_froms()[0].name
            params = statement.compile().params
            if table == "users":
                assert params["id_1"] == 17
                value = 17
            elif table == "tenants":
                assert params["id_1"] == 5
                value = 5
            elif table == "tenant_users":
                assert (params["tenant_id_1"], params["user_id_1"], params["channel_1"]) == (5, 17, "web")
                value = SimpleNamespace(role_id=1)
            else:
                assert table == "workspace_roles"
                value = "owner"
            return SimpleNamespace(scalar_one_or_none=lambda: value)

        async def scalars(self, statement):
            assert statement.get_final_froms()[0].name == "connector_providers"
            assert statement.compile().params["id_1"] == 17
            return []

    with tenant_scope(5), permission_scope(SimpleNamespace(id=17, is_active=True)):
        with pytest.raises(ConnectionDenied, match="connection_unavailable"):
            await _folder_choices(Session(), SimpleNamespace(tenant_id=5), 17)
