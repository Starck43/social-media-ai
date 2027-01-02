"""Synthetic Drive v3 transport for file task and persistence checks."""

import httpx

from app.integrations.google_drive import api


def mount_drive(monkeypatch, slot):
    slot.file = dict(
        id="note", name="file.txt", size="5", version="17", parents=["chosen"], mimeType="text/plain", trashed=False
    )
    slot.parent = dict(id="chosen", name="Reports", parents=["home"], mimeType=api._FOLDER, trashed=False)
    slot.conflict = slot.timeout = False
    slot.calls = []

    def respond(req):
        assert req.url.host == "www.googleapis.com" and req.headers["authorization"] == "Bearer synthetic"
        slot.calls.append(req)
        if req.method == "POST":
            assert req.url.path == "/upload/drive/v3/files"
            assert (
                b'"id": "generated"' in req.content
                and b'"parents": ["chosen"]' in req.content
                and b"new text" in req.content
            )
            if slot.timeout:
                raise httpx.ReadTimeout("synthetic")
            return httpx.Response(200, json=dict(slot.file, id="generated", name="new.txt", size="8"))
        assert req.method == "GET"
        if req.url.path.endswith("/chosen"):
            return httpx.Response(200, json=slot.parent)
        if req.url.path.endswith("/note"):
            if req.url.params.get("alt") == "media":
                return httpx.Response(200, content=b"hello")
            return httpx.Response(200, json=slot.file)
        if req.url.path.endswith("/generateIds"):
            return httpx.Response(200, json={"ids": ["generated"]})
        assert "'chosen' in parents" in req.url.params["q"]
        if "name =" in req.url.params["q"]:
            return httpx.Response(200, json={"files": [slot.file] if slot.conflict else []})
        return httpx.Response(200, json={"files": [slot.file]})

    client = httpx.AsyncClient
    monkeypatch.setattr(api.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    return slot
