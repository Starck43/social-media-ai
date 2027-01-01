"""In-memory Drive v3 transport; no app database, endpoint or user credentials."""

import json
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from app.integrations.google_drive import api

__source_only__ = True

PARENT = dict(id="work", name="Work", parents=["home"], mimeType=api._FOLDER, trashed=False)
FILE = dict(id="note", name="file.txt", size="5", version="17", parents=["work"], mimeType="text/plain", trashed=False)


def drive(monkeypatch, respond):
    client = httpx.AsyncClient

    def request(req):
        assert req.url.host == "www.googleapis.com" and req.url.scheme == "https"
        assert req.headers["authorization"] == "Bearer synthetic"
        if req.url.path.endswith("/work"):
            return httpx.Response(200, json=PARENT)
        return respond(req)

    monkeypatch.setattr(
        api.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(request), **kwargs)
    )
    return api.DriveMetadata("synthetic")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "moved", "overlimit", "shortcut", "redirect", "modified", "invalid"])
async def test_read_checks_parent_type_bounds_and_version(monkeypatch, case):
    fetched = []

    def respond(req):
        assert req.method == "GET" and req.url.path.endswith("/note")
        if req.url.params.get("alt") == "media":
            fetched.append(True)
            if case == "redirect":
                return httpx.Response(302, headers={"Location": "https://untrusted.invalid"})
            return httpx.Response(200, content=b"h\x00llo" if case == "invalid" else b"hello")
        item = dict(FILE)
        if case == "moved":
            item.update(parents=["other"])
        elif case == "overlimit":
            item.update(size="999999")
        elif case == "shortcut":
            item.update(mimeType="application/vnd.google-apps.shortcut")
        elif case == "modified" and fetched:
            item.update(version="18")
        return httpx.Response(200, json=item)

    client = drive(monkeypatch, respond)
    if case == "ok":
        assert await client.read_text("home", "work", "note") == {"name": "file.txt", "text": "hello"}
    else:
        with pytest.raises(api.DriveError):
            await client.read_text("home", "work", "note")
    assert len(fetched) == int(case not in {"moved", "overlimit", "shortcut"})


@pytest.mark.asyncio
async def test_only_supported_files_listed(monkeypatch):
    def respond(req):
        assert "'work' in parents" in req.url.params["q"]
        return httpx.Response(200, json={"files": [FILE, dict(FILE, name="skip.csv")], "nextPageToken": "page2"})

    result = await drive(monkeypatch, respond).files("home", "work")
    assert result == {"files": [{"id": "note", "name": "file.txt", "size": 5}], "next_page_token": "page2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "conflict", "duplicate_id", "timeout", "wrong_parent"])
async def test_create_rechecks_conflict_and_never_retries(monkeypatch, case):
    uploads = []
    name = "L'été.txt"
    text = "Тест"
    prepared = False

    def respond(req):
        if req.url.path.endswith("/generateIds"):
            assert req.method == "GET" and req.url.params["count"] == "1"
            return httpx.Response(200, json={"ids": ["newID"]})
        if req.method == "GET":
            assert req.url.params["q"] == r"'work' in parents and name = 'L\'été.txt' and trashed = false"
            return httpx.Response(200, json={"files": [FILE] if prepared and case == "conflict" else []})
        assert req.method == "POST" and req.url.path == "/upload/drive/v3/files"
        uploads.append(req)
        message = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + req.headers["content-type"].encode() + b"\r\n\r\n" + req.content
        )
        metadata, body = message.iter_parts()
        assert json.loads(metadata.get_payload(decode=True)) == {
            "id": "newID",
            "name": name,
            "parents": ["work"],
            "mimeType": "text/plain",
        }
        assert body.get_payload(decode=True) == text.encode()
        if case == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if case == "duplicate_id":
            return httpx.Response(409)
        return httpx.Response(
            200,
            json=dict(
                FILE,
                id="newID",
                name=name,
                size=str(len(text.encode())),
                parents=["other" if case == "wrong_parent" else "work"],
            ),
        )

    client = drive(monkeypatch, respond)
    assert await client.prepare_create("home", "work", name, text) == "newID"
    prepared = True
    writer = api.DriveMetadata("synthetic")
    if case == "ok":
        assert await writer.create_text("home", "work", name, text, "newID") == {"id": "newID", "name": name}
    else:
        code = "drive_name_conflict" if case in {"conflict", "duplicate_id"} else "drive_create_unknown"
        with pytest.raises(api.DriveError, match=code):
            await writer.create_text("home", "work", name, text, "newID")
    assert len(uploads) == int(case != "conflict")


@pytest.mark.parametrize(
    "name,text", [("../file.txt", "x"), ("notes.pdf", "x"), ("note.txt", ""), ("note.txt", "я" * 4097)]
)
def test_invalid_writes_rejected_before_transport(name, text):
    with pytest.raises(api.DriveError, match="drive_invalid_text"):
        api.validate_create(name, text)
