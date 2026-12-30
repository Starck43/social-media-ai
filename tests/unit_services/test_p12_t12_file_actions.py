"""Synthetic no-DB/no-network tests for private file actions, not production approval."""

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app.integrations.file_workspace.original_open import OriginalOpenContext
from app.integrations.file_workspace.yandex_content import DownloadedText, FileDownloadUnavailable, YandexTextClient
from app.services.file_workspace.action_forms import action_form, action_token
from app.services.file_workspace.file_content import FileContentService

SCOPE = dict(tenant_id=1, actor_id=2, connection_id=3, object_id=4)


def run(coro):
    return asyncio.run(coro)


def response(data, status=200, extra=b""):
    return (
        b"HTTP/1.1 "
        + str(status).encode()
        + b" OK\r\nContent-Length: "
        + str(len(data)).encode()
        + b"\r\n"
        + extra
        + b"\r\n"
        + data
    )


class Reader:
    def __init__(self, raw):
        self.raw = raw

    async def read(self, maximum):
        chunk, self.raw = self.raw[:maximum], self.raw[maximum:]
        return chunk


class Writer:
    def __init__(self):
        self.request = b""
        self.closed = False

    def write(self, data):
        self.request += data

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def stream_client(payload=b"hello\nworld", *, link=None, second=None, body=None, storage=None, first=None):
    metadata = dict(
        path="disk:/root/file.txt",
        name="file.txt",
        type="file",
        size=len(payload),
        md5=hashlib.md5(payload, usedforsecurity=False).hexdigest(),
        modified="2026-01-01",
    )
    link = link or dict(href="https://downloader.dst.yandex.ru/disk/opaque?x=1", method="GET", templated=False)
    raws = [
        first or response(json.dumps(metadata).encode()),
        response(json.dumps(link).encode()),
        body or response(payload),
        response(json.dumps(second or metadata).encode()),
    ]
    if storage is not None:
        raws.insert(3, storage)
    calls, writers = [], []

    async def open_(host):
        calls.append(host)
        w = Writer()
        writers.append(w)
        return Reader(raws.pop(0)), w

    return YandexTextClient(_opener=open_), calls, writers


def test_download_is_pinned_bounded_and_has_no_version():
    client, calls, writers = stream_client()
    result = run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert result.payload == b"hello\nworld" and result.provider_version is None
    assert calls == ["cloud-api.yandex.net", "cloud-api.yandex.net", "downloader.dst.yandex.ru", "cloud-api.yandex.net"]
    assert all(w.closed and b"Authorization: OAuth SYNTHETIC" in w.request for w in writers)
    assert "SYNTHETIC" not in repr(result)


@pytest.mark.parametrize("authority", ["downloader.disk.yandex.ru", "downloader.disk.yandex.ru:443"])
def test_live_disk_host_matches_pinned_peer_and_request(authority):
    link = dict(href=f"https://{authority}/disk/opaque%3D?hash=private-value", method="GET", templated=False)
    client, calls, writers = stream_client(link=link)
    result = run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert result.payload == b"hello\nworld" and result.provider_version is None
    assert calls == [
        "cloud-api.yandex.net",
        "cloud-api.yandex.net",
        "downloader.disk.yandex.ru",
        "cloud-api.yandex.net",
    ]
    assert writers[2].request.startswith(
        b"GET /disk/opaque%3D?hash=private-value HTTP/1.1\r\nHost: downloader.disk.yandex.ru\r\n"
    )
    assert all(w.closed and b"Authorization: OAuth SYNTHETIC" in w.request for w in writers)
    assert "private-value" not in repr(result)


@pytest.mark.parametrize(
    "link",
    [
        dict(href="https://mds.storage.yandex.net/disk/key", method="GET", templated=False),
        dict(href="https://evil.example/disk/key", method="GET", templated=False),
        dict(href="https://downloader.disk.yandex.ru.example/disk/key", method="GET", templated=False),
        dict(href="https://cloud-api.yandex.net/disk/key", method="GET", templated=False),
        dict(href="https://downloader.dst.yandex.ru/disk/%2e%2e/a", method="GET", templated=False),
        dict(href="https://downloader.dst.yandex.ru/disk/a?token=secret", method="GET", templated=False),
        dict(href="https://downloader.dst.yandex.ru/disk/a", method="POST", templated=False),
    ],
)
def test_download_rejects_untrusted_link_without_opening_it(link):
    client, calls, writers = stream_client(link=link)
    with pytest.raises(FileDownloadUnavailable) as err:
        run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert str(err.value) == "file_download_unavailable" and len(calls) == 2
    assert all(w.closed for w in writers)


@pytest.mark.parametrize(
    "body",
    [
        response(b"", 302, b"Location: https://evil.example/\r\n"),
        response(b"a", 200, b"Content-Encoding: gzip\r\n"),
        response(b"a", 200, b"Content-Range: bytes 0-0/1\r\n"),
        b"HTTP/1.1 200 OK\r\nContent-Length: 9999999\r\n\r\n",
    ],
)
@pytest.mark.parametrize("host", ["downloader.dst.yandex.ru", "downloader.disk.yandex.ru"])
def test_http_failures_close_streams(body, host):
    link = dict(href=f"https://{host}/disk/opaque", method="GET", templated=False)
    client, calls, writers = stream_client(body=body, link=link)
    with pytest.raises(FileDownloadUnavailable):
        run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert len(calls) == 3 and all(w.closed for w in writers)


_STORAGE_HOST = "mds.storage.yandex.net"
_STORAGE_PATH = "/rdisk/" + "a" * 64 + "/12345678/" + "B" * 86 + "=="
_STORAGE_TARGET = _STORAGE_PATH + "?sig=private%3D"
_LOCATION = f"https://{_STORAGE_HOST}{_STORAGE_TARGET}"


def location_header(url=_LOCATION):
    return f"Location: {url}\r\n".encode()


def test_metadata_redirect_cannot_open_storage():
    client, calls, writers = stream_client(first=response(b"", 302, location_header()))
    with pytest.raises(FileDownloadUnavailable):
        run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert calls == ["cloud-api.yandex.net"] and writers[0].closed


def test_storage_host_rejects_oauth_before_open():
    client, calls, writers = stream_client()
    with pytest.raises(ValueError):
        run(client._get(_STORAGE_HOST, _STORAGE_TARGET, "SYNTHETIC", 1024))
    assert not calls and not writers


@pytest.mark.parametrize("authority", [_STORAGE_HOST, _STORAGE_HOST + ":443"])
@pytest.mark.parametrize("host", ["downloader.dst.yandex.ru", "downloader.disk.yandex.ru"])
def test_one_storage_hop_uses_fresh_request_without_credentials(host, authority):
    link = dict(href=f"https://{host}/disk/opaque?hash=original", method="GET", templated=False)
    headers = location_header(f"https://{authority}{_STORAGE_TARGET}") + b"Set-Cookie: id=secret\r\n"
    client, calls, writers = stream_client(
        link=link, body=response(b"unused", 302, headers), storage=response(b"hello\nworld")
    )
    result = run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert result.payload == b"hello\nworld" and result.provider_version is None
    api = "cloud-api.yandex.net"
    assert calls == [api, api, host, _STORAGE_HOST, api]
    assert all(w.closed for w in writers)
    assert all(b"Authorization: OAuth SYNTHETIC\r\n" in writers[i].request for i in (0, 1, 2, 4))
    assert (
        writers[3].request
        == (
            f"GET {_STORAGE_TARGET} HTTP/1.1\r\nHost: {_STORAGE_HOST}\r\n"
            "Accept: */*\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode()
    )


@pytest.mark.parametrize(
    "body",
    [
        response(b"", 301, location_header()),
        response(b"", 307, location_header()),
        response(b"", 302),
        response(b"", 302, location_header() * 2),
        response(b"", 302, location_header(_LOCATION.replace("https:", "http:"))),
        response(b"", 302, location_header(_STORAGE_TARGET)),
        response(b"", 302, location_header(_LOCATION.replace(_STORAGE_HOST, _STORAGE_HOST + ".evil.example"))),
        response(b"", 302, location_header(_LOCATION.replace(_STORAGE_HOST, _STORAGE_HOST + ":444"))),
        response(b"", 302, location_header(_LOCATION.replace(_STORAGE_HOST, "user@" + _STORAGE_HOST))),
        response(b"", 302, location_header(_LOCATION.replace(_STORAGE_HOST, "downloader.disk.yandex.ru"))),
        response(b"", 302, location_header(_LOCATION.replace("/rdisk/", "/else/"))),
        response(b"", 302, location_header(_LOCATION.replace("12345678", "%2e%2e"))),
        response(b"", 302, location_header(_LOCATION + "#fragment")),
        response(b"", 302, location_header(_LOCATION + "&%61ccess_token=secret")),
        response(b"", 302, location_header(_LOCATION + "&sig=%53YNTHETIC")),
        response(b"", 302, location_header(_LOCATION + "&x=%0D%0A")),
    ],
)
def test_bad_storage_redirect_stops_at_downloader(body):
    client, calls, writers = stream_client(body=body)
    with pytest.raises(FileDownloadUnavailable, match="^file_download_unavailable$") as err:
        run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert err.value.__context__ is None
    assert len(calls) == 3 and all(w.closed for w in writers)


@pytest.mark.parametrize(
    "storage, expected_calls",
    [
        (response(b"", 302, location_header()), 4),
        (response(b"", 200, b"Content-Encoding: gzip\r\n"), 4),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 9999999\r\n\r\n", 4),
        (response(b"wrong bytes"), 5),
    ],
)
def test_storage_rejects_chains_oversize_encoding_and_checksum_mismatch(storage, expected_calls):
    client, calls, writers = stream_client(body=response(b"", 302, location_header()), storage=storage)
    with pytest.raises(FileDownloadUnavailable):
        run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))
    assert calls[3] == _STORAGE_HOST and len(calls) == expected_calls
    assert all(w.closed for w in writers)


def test_checksum_and_metadata_change_fail_closed():
    for client in (
        stream_client(payload=b"hi", body=response(b"no"))[0],
        stream_client(
            second=dict(
                path="disk:/root/file.txt", name="file.txt", type="file", size=11, md5="0" * 32, modified="changed"
            )
        )[0],
    ):
        with pytest.raises(FileDownloadUnavailable):
            run(client.download(path="disk:/root/file.txt", name="file.txt", token="SYNTHETIC"))


def access(revision="consent"):
    context = OriginalOpenContext(
        1, 2, 3, 4, "disk:/root/file.txt", "root", "policy", "credential", 1, datetime.now(timezone.utc)
    )
    return SimpleNamespace(context=context, name="file.txt", token="SYNTHETIC", processing_revision=revision)


def test_original_download_shares_one_budget_across_storage_hop(monkeypatch):
    deadlines = []
    timeout = asyncio.timeout

    def record_timeout(seconds):
        deadlines.append(seconds)
        return timeout(seconds)

    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    manager = SimpleNamespace(authorize=AsyncMock(return_value=access()))
    client, calls, writers = stream_client(
        body=response(b"", 302, location_header()), storage=response(b"hello\nworld")
    )
    result = run(FileContentService(manager, client=client).original(**SCOPE))
    assert result.payload == b"hello\nworld" and calls[3] == _STORAGE_HOST
    assert manager.authorize.await_count == 2 and all(w.closed for w in writers)
    # Outer service and nested client budgets start once, before all five requests.
    assert deadlines[:2] == [25.0, 25.0]
    assert all(0 < seconds <= 1 for seconds in deadlines[2:])


def test_content_reauthorizes_and_preview_uses_same_consent():
    a = access()
    manager = SimpleNamespace(authorize=AsyncMock(return_value=a))
    client = SimpleNamespace(download=AsyncMock(return_value=DownloadedText(b"first\nsecond")))
    service = FileContentService(manager, client=client)
    evidence = run(service.preview(**SCOPE, start=2, end=2))
    assert evidence.excerpts[0].text == "second"
    assert evidence.context.processing_policy_key == "consent" and evidence.provider_version is None
    assert manager.authorize.await_count == 2
    assert manager.authorize.await_args_list[1].kwargs["previous"] is a
    assert all(c.kwargs["processing"] is True for c in manager.authorize.await_args_list)


@pytest.mark.parametrize(
    "download", [DownloadedText(b"x" * 262145), SimpleNamespace(payload=b"bad"), DownloadedText("not bytes")]
)
def test_untrusted_client_result_never_released(download):
    manager = SimpleNamespace(authorize=AsyncMock(return_value=access()))
    client = SimpleNamespace(download=AsyncMock(return_value=download))
    with pytest.raises(FileDownloadUnavailable):
        run(FileContentService(manager, client=client).original(**SCOPE))


def test_changed_authority_denied_and_range_checked_before_fetch():
    manager = SimpleNamespace(authorize=AsyncMock(side_effect=[access(), access("changed")]))
    client = SimpleNamespace(download=AsyncMock(return_value=DownloadedText(b"hi")))
    service = FileContentService(manager, client=client)
    with pytest.raises(FileDownloadUnavailable):
        run(service.original(**SCOPE))
    with pytest.raises(FileDownloadUnavailable):
        run(service.preview(**SCOPE, start=1, end=33))
    assert client.download.await_count == 1


class Request:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers if headers is not None else {"content-type": "application/x-www-form-urlencoded"}

    async def stream(self):
        yield self.body


def test_action_tokens_bind_session_and_all_scope_fields():
    session = {}
    token = action_token(session, "key", **SCOPE)
    assert token == action_token(session, "key", **SCOPE)
    for field in SCOPE:
        changed = dict(SCOPE)
        changed[field] += 1
        assert token != action_token(session, "key", **changed)
    assert token != action_token({}, "key", **SCOPE)
    with pytest.raises(ValueError):
        action_token({}, "key", **dict(SCOPE, actor_id=True))


def test_strict_action_form():
    token = "a" * 64
    assert (
        run(
            action_form(Request(urlencode({"_csrf": token, "confirm": "forget"}).encode()), {"_csrf", "confirm"}, token)
        )["confirm"]
        == "forget"
    )
    for body, headers in [
        (("_csrf=" + token + "&confirm=forget&confirm=forget").encode(), None),
        (("_csrf=" + token + "&confirm=%ZZ").encode(), None),
        (("_csrf=" + "b" * 64 + "&confirm=forget").encode(), None),
        (b"x" * 2049, None),
        (("_csrf=" + token + "&confirm=forget").encode(), {"content-type": "application/json"}),
        (
            ("_csrf=" + token + "&confirm=forget").encode(),
            {"content-type": "application/x-www-form-urlencoded", "content-length": "1"},
        ),
    ]:
        with pytest.raises(ValueError):
            run(action_form(Request(body, headers), {"_csrf", "confirm"}, token))


def test_template_escapes_inert_text_and_has_no_implicit_consent_or_scripts():
    env = Environment(
        loader=FileSystemLoader("app/web/templates"), autoescape=select_autoescape(["html"]), undefined=StrictUndefined
    )
    env.globals["static_v"] = lambda p: "/static/" + p
    preview = SimpleNamespace(
        line_count=1, excerpts=[SimpleNamespace(start=1, end=1, text="<script>attack()</script>")]
    )
    rendered = env.get_template("web/file_workspace.html").render(
        file={"id": 4, "name": "<img src=x>"},
        connection_id=3,
        action_url="/web/knowledge/files/4/workspace",
        file_csrf="a" * 64,
        consent={"processing": False, "retention": False},
        records=[],
        results_enabled=True,
        preview=preview,
        result=None,
    )
    assert "<script>" not in rendered and "&lt;script&gt;attack()&lt;/script&gt;" in rendered
    assert "&lt;img src=x&gt;" in rendered and rendered.count('value="" selected') == 2
    assert "<script " not in rendered and "checked" not in rendered


def test_content_authority_checks_scope_policy_and_reauthorization():
    from contextlib import asynccontextmanager

    from sqlalchemy import Column, Integer, MetaData, String, Table
    from sqlalchemy.orm import registry

    from app.integrations.file_workspace.original_open import OriginalOpenContext, context_live
    from app.integrations.file_workspace.policy import FileOperation
    from tests.shared.file_private_storage import source_module

    meta = MetaData()
    objects = Table(
        "objects",
        meta,
        *[
            Column(n, Integer if n in ("id", "tenant_id", "connection_id") else String, primary_key=n == "id")
            for n in ("id", "tenant_id", "connection_id", "root_key", "kind", "lifecycle_state")
        ],
    )
    mounts = Table(
        "mounts",
        meta,
        *[Column(n, Integer, primary_key=n == "connection_id") for n in ("tenant_id", "connection_id", "owner_id")],
    )

    class FileCatalogObject:
        pass

    class FileInsightMount:
        pass

    mapper = registry()
    mapper.map_imperatively(FileCatalogObject, objects)
    mapper.map_imperatively(FileInsightMount, mounts)

    class ConnectionDenied(Exception):
        pass

    row = SimpleNamespace(path="disk:/root/file.txt", name="file.txt", observation_number=1)
    mount = SimpleNamespace(processing_allowed=True, policy_revision="policy-v1", consent_revision="revision1")
    secret = SimpleNamespace(secret_encrypted="encrypted")
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=lambda q: mount if "mounts" in str(q) else row), get=AsyncMock(return_value=secret)
    )
    connection = SimpleNamespace(config={}, account_key="account")
    policy = SimpleNamespace(permits=lambda path, operation: True)

    @asynccontextmanager
    async def owned(tenant_id, actor_id, connection_id, *, grant_group):
        assert (tenant_id, actor_id, connection_id) == (1, 2, 3)
        assert grant_group is None
        yield session, connection, policy, "root"

    mod = source_module(
        "app/models/managers/file_content_manager.py",
        "_file_content_manager_tests",
        dict(
            OriginalOpenContext=OriginalOpenContext,
            context_live=context_live,
            FileOperation=FileOperation,
            FileCatalogObject=FileCatalogObject,
            WorkspaceConnectionSecret=object,
            FileInsightMount=FileInsightMount,
            _key=lambda x: x,
            _owned=owned,
            _policy_key=lambda x: "policy",
            POLICY_REVISION="policy-v1",
            ConnectionDenied=ConnectionDenied,
            decrypt_secret=lambda x: "SYNTHETIC",
        ),
        ("app.",),
    )
    manager = mod.FileContentManager(enabled=True)
    first = run(manager.authorize(**SCOPE, processing=True))
    assert first.processing_revision == "revision1"
    assert run(manager.authorize(**SCOPE, processing=True, previous=first)) == first
    mount.consent_revision = "revision2"
    with pytest.raises(ConnectionDenied):
        run(manager.authorize(**SCOPE, processing=True, previous=first))
    mount.processing_allowed = False
    with pytest.raises(ConnectionDenied):
        run(manager.authorize(**SCOPE, processing=True))
    assert run(manager.authorize(**SCOPE, processing=False)).processing_revision is None
    policy.permits = lambda path, operation: False
    with pytest.raises(ConnectionDenied):
        run(manager.authorize(**SCOPE, processing=False))
    with pytest.raises(ConnectionDenied):
        run(mod.FileContentManager().authorize(**SCOPE))


def test_private_routes_are_post_csrf_scoped_and_recheck_consent():
    import re

    import httpx
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from starlette.middleware.sessions import SessionMiddleware

    from tests.shared.file_private_storage import source_module

    class ConnectionDenied(Exception):
        pass

    class PrivateInsightUnavailable(Exception):
        pass

    settings = SimpleNamespace(
        FILE_CATALOG_UI_ENABLED=True,
        FILE_WORKSPACE_ACTIONS_ENABLED=True,
        FILE_PRIVATE_RESULTS_UI_ENABLED=True,
        SECRET_KEY="synthetic-session-key",
        CREDENTIALS_KEY="not-used",
    )
    consent = {"processing": True, "retention": True, "revision": "rev1"}
    record = {"id": "a" * 32, "captured_at": "2026-01-01", "expires_at": "2026-01-02"}
    payload = {"binding": {"consent_revision": "rev1"}, "excerpts": [], "candidates": []}
    manager = SimpleNamespace(
        consent_state=AsyncMock(side_effect=lambda **k: dict(consent)),
        list_results=AsyncMock(return_value=[record]),
        set_consent=AsyncMock(),
        forget_object=AsyncMock(),
        get=AsyncMock(return_value=SimpleNamespace(payload=json.dumps(payload))),
    )
    catalog = SimpleNamespace(detail=AsyncMock(return_value={"id": 4, "name": "test.txt", "kind": "file"}))
    preview = SimpleNamespace(
        context=SimpleNamespace(processing_policy_key="rev1"),
        line_count=1,
        excerpts=[SimpleNamespace(start=1, end=1, text="quote")],
    )
    content = SimpleNamespace(
        original=AsyncMock(return_value=SimpleNamespace(payload=b"hi")), preview=AsyncMock(return_value=preview)
    )
    env = Environment(
        loader=FileSystemLoader("app/web/templates"), autoescape=select_autoescape(["html"]), undefined=StrictUndefined
    )
    env.globals["static_v"] = lambda p: "/static/" + p

    def render(request, name, **values):
        return HTMLResponse(env.get_template(name).render(**values))

    mod = source_module(
        "app/web/file_workspace.py",
        "_file_workspace_routes_tests",
        dict(
            settings=settings,
            PrivateCipher=object,
            FileDownloadUnavailable=FileDownloadUnavailable,
            FileContentManager=object,
            FileInsightManager=object,
            POLICY_REVISION="p",
            PrivateInsightUnavailable=PrivateInsightUnavailable,
            ConnectionDenied=ConnectionDenied,
            action_form=action_form,
            action_token=action_token,
            FileContentService=object,
            render=render,
            catalog=catalog,
        ),
        ("app.",),
    )
    mod._manager = lambda: manager
    mod._content = lambda: content
    app = FastAPI()
    app.include_router(mod.router, prefix="/web")
    app.add_middleware(SessionMiddleware, secret_key="synthetic-session-key", https_only=True)

    @app.middleware("http")
    async def actor(request, call_next):
        request.state.web_user = SimpleNamespace(id=2)
        request.state.tenant_id = 1
        return await call_next(request)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.local") as c:
            url = "/web/knowledge/files/4/workspace?connection_id=3"
            page = await c.get(url)
            assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
            assert "default-src 'none'" in page.headers["content-security-policy"]
            assert content.original.await_count == content.preview.await_count == 0
            token = re.search(r'name="_csrf" value="([a-f0-9]+)"', page.text).group(1)
            actions = re.findall(r'<form action="([^"]+)" method="post"', page.text)
            operations = ("original", "consent", "preview", "result", "forget")
            assert actions == [f"/web/knowledge/files/4/workspace/{op}?connection_id=3" for op in operations]
            original_url, consent_url, preview_url, result_url, forget_url = actions
            bad = await c.post(original_url, data={"_csrf": "bad"})
            assert bad.status_code == 403 and content.original.await_count == 0
            ok = await c.post(original_url, data={"_csrf": token})
            assert ok.status_code == 200 and ok.content == b"hi" and "attachment" in ok.headers["content-disposition"]
            assert "sandbox" in ok.headers["content-security-policy"]
            content.original.assert_awaited_once_with(**SCOPE)
            result = await c.post(preview_url, data={"_csrf": token, "start": "1", "end": "1"})
            assert result.status_code == 200 and "quote" in result.text
            content.preview.assert_awaited_once_with(**SCOPE, start=1, end=1)
            saved = await c.post(result_url, data={"_csrf": token, "result_id": record["id"]})
            assert saved.status_code == 200
            manager.get.assert_awaited_once_with(**SCOPE, result_id=record["id"])
            forgotten = await c.post(forget_url, data={"_csrf": token, "confirm": "forget"})
            assert forgotten.status_code == 303 and forgotten.headers["location"] == url
            manager.forget_object.assert_awaited_once_with(**SCOPE)
            changed = await c.post(consent_url, data={"_csrf": token, "processing": "1", "retention": "0"})
            assert changed.status_code == 303 and changed.headers["location"] == url
            manager.set_consent.assert_awaited_once_with(
                tenant_id=1, actor_id=2, connection_id=3, processing=True, retention=False, policy_revision="p"
            )
            consent["revision"] = "rev2"
            result = await c.post(preview_url, data={"_csrf": token, "start": "1", "end": "1"})
            assert result.status_code == 404 and "quote" not in result.text
            assert (await c.get(url + "&connection_id=3")).status_code == 404
            assert (await c.get(url + "&path=secret")).status_code == 404
            settings.FILE_WORKSPACE_ACTIONS_ENABLED = False
            assert (await c.get(url)).status_code == 404

    run(exercise())
