"""Offline tests. Only the HTTPS connection and operator input are simulated."""

import hashlib
import json
import re
import warnings
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.ops import yandex_disk_probe as probe

TOKEN = "synthetic-oauth-test-token"
FOLDER = "disk:/AI Assistant"
UPLOAD = "https://uploader1d.dst.yandex.net:443/upload-target"


@pytest.fixture
def transport(monkeypatch):
    replies = deque()
    calls = []

    class Connection:
        def __init__(self, host, *, port, timeout):
            assert host in ("cloud-api.yandex.net", "uploader1d.dst.yandex.net", "uploader72a.disk.yandex.net")
            assert port == 443 and timeout == 10
            self.host = host

        def request(self, method, target, *, body, headers):
            if self.host == "cloud-api.yandex.net":
                assert headers["Authorization"] == f"OAuth {TOKEN}"
            else:
                assert "Authorization" not in headers
                assert TOKEN not in target
            calls.append((self.host, method, target, body))

        def getresponse(self):
            status, data = replies.popleft()
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            return nullcontext(SimpleNamespace(status=status, read=lambda size: raw[:size]))

        def close(self):
            pass

    monkeypatch.setattr(probe.http.client, "HTTPSConnection", Connection)
    return replies, calls


def folder(*paths):
    return {"path": FOLDER, "type": "dir", "_embedded": {"total": len(paths), "items": [{"path": p} for p in paths]}}


def ticket(href):
    return {"href": href, "method": "PUT", "templated": False}


def scenario(replies, monkeypatch, *, original_status=409, after=None, extra=False):
    nonce = "c37c5445e50f4450b0d6da2677c3dd53"
    name = f"{FOLDER}/p23-t19-{nonce}.txt"
    monkeypatch.setattr(probe.uuid, "uuid4", lambda: SimpleNamespace(hex=nonce))
    file = {
        "path": name,
        "type": "file",
        "sha256": hashlib.sha256(probe.COMPETITOR).hexdigest(),
        "size": len(probe.COMPETITOR),
        "resource_id": "synthetic-identity",
        "revision": 1234,
    }
    replies.extend(
        [
            (200, folder()),
            (200, ticket(f"{UPLOAD}/original")),
            (200, ticket("https://uploader72a.disk.yandex.net/upload-target/competing")),
            (200, folder()),
            (201, None),
            (200, file),
            (200, folder(name)),
            (original_status, None),
            (200, {**file, **(after or {})}),
            (200, folder(name, f"{name}.alternate") if extra else folder(name)),
        ]
    )
    return name


@pytest.mark.parametrize("create_folder", [False, True])
def test_competing_file_preserved(transport, monkeypatch, create_folder):
    replies, calls = transport
    if create_folder:
        replies.extend([(404, None), (201, None)])
    path = scenario(replies, monkeypatch).removeprefix("disk:")
    probe.probe(TOKEN)
    assert not replies
    if create_folder:
        assert calls[1][1:3] == ("PUT", "/v1/disk/resources?path=%2FAI+Assistant")
    tickets = [urlsplit(call[2]) for call in calls if "/upload?" in call[2]]
    assert [parse_qs(ticket.query) for ticket in tickets] == [{"path": [path], "overwrite": ["false"]}] * 2
    uploads = [call[1:] for call in calls if call[0] != "cloud-api.yandex.net"]
    assert uploads == [
        ("PUT", "/upload-target/competing", probe.COMPETITOR),
        ("PUT", "/upload-target/original", probe.FIRST),
    ]


@pytest.mark.parametrize(
    "href",
    [
        "https://uploader1d.disk.yandex.net.evil.example/upload-target/test",
        "http://uploader1d.dst.yandex.net/upload-target/test",
        "https://uploader1d.dst.yandex.net:444/upload-target/test",
        "https://uploader1d.dst.yandex.net@other.example/upload-target/test",
        "https://uploader1d.dst.yandex.net.evil.example/upload-target/test",
        "https://uploader1d.dst.yandex.net/elsewhere/test",
        f"{UPLOAD}/../elsewhere",
        f"{UPLOAD}/%2Felsewhere",
        f"{UPLOAD}/test#secret",
        f"{UPLOAD}/test\n",
    ],
)
def test_refuses_unapproved_upload_target(transport, href):
    replies, calls = transport
    replies.extend([(200, folder()), (200, ticket(href))])
    with pytest.raises(probe.ProbeError, match="upload URL"):
        probe.probe(TOKEN)
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("status", "message"),
    [(201, "Unsafe HTTP 201"), (202, "Pending HTTP 202"), (302, "HTTP 409"), (412, "HTTP 409"), (500, "HTTP 409")],
)
def test_non_conflict_outcome_is_inconclusive_without_retry(transport, monkeypatch, status, message):
    replies, calls = transport
    scenario(replies, monkeypatch, original_status=status)
    with pytest.raises(probe.ProbeError, match=message):
        probe.probe(TOKEN)
    assert len(calls) == 8


@pytest.mark.parametrize(
    ("after", "extra"),
    [({"revision": 5678}, False), ({"resource_id": "new-id"}, False), ({"sha256": "incorrect"}, False), ({}, True)],
)
def test_requires_content_identity_revision_and_exact_listing(transport, monkeypatch, after, extra):
    replies, calls = transport
    scenario(replies, monkeypatch, after=after, extra=extra)
    with pytest.raises(probe.ProbeError, match="competing file|competitor identity"):
        probe.probe(TOKEN)
    assert 9 <= len(calls) <= 10


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (folder(f"{FOLDER}/preexisting"), "must be empty"),
        ({**folder(), "path": "disk:/another-folder"}, "exact test folder"),
        ({**folder(), "_embedded": {"total": 3, "items": []}}, "complete test folder listing"),
        (b" " * (probe.MAX_BODY + 1), "size limit"),
    ],
)
def test_refuses_unverified_or_nonempty_folder(transport, data, message):
    replies, calls = transport
    replies.append((200, data))
    with pytest.raises(probe.ProbeError, match=message):
        probe.probe(TOKEN)
    assert len(calls) == 1


@pytest.mark.parametrize("operator", ["noninteractive", "declines", "echo_unavailable", "response_error"])
def test_operator_refusals_and_sanitized_errors(operator, transport, monkeypatch, capsys):
    replies, calls = transport
    monkeypatch.setattr(probe.sys, "argv", ["yandex_disk_probe.py"])
    monkeypatch.setattr(probe.sys.stdin, "isatty", lambda: operator != "noninteractive")
    monkeypatch.setattr(probe.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(probe, "open", lambda *args, **kwargs: nullcontext(), raising=False)
    monkeypatch.setattr("builtins.input", lambda _prompt: "" if operator == "declines" else probe.CONSENT)
    tokens_requested = []

    def hidden_input(_prompt):
        tokens_requested.append(True)
        if operator == "echo_unavailable":
            warnings.warn("warning contains a secret", probe.getpass.GetPassWarning)
        return TOKEN

    monkeypatch.setattr(probe.getpass, "getpass", hidden_input)
    replies.append((200, f"bad json {TOKEN}".encode()))
    assert probe.main() == (2 if operator in ("noninteractive", "declines") else 1)
    assert len(tokens_requested) == (operator in ("echo_unavailable", "response_error"))
    assert len(calls) == (operator == "response_error")
    assert not re.search(r"synthetic-oauth-test-token|warning contains a secret", capsys.readouterr().err)


def test_refuses_tls_key_logging(transport, monkeypatch, capsys):
    _, calls = transport
    monkeypatch.setattr(probe.sys, "argv", ["yandex_disk_probe.py"])
    monkeypatch.setattr(probe.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(probe.sys.stderr, "isatty", lambda: True)
    monkeypatch.setenv("SSLKEYLOGFILE", "synthetic-sensitive-path")
    assert probe.main() == 2
    assert not calls
    assert "synthetic-sensitive-path" not in capsys.readouterr().err
