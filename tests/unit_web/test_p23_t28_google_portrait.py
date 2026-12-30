"""Google profile photo boundary. Only DNS and the TLS peer are synthetic."""

import io
import socket

import pytest
from PIL import Image

from app.services.auth import google_portrait as photos

_HOST = "lh3.googleusercontent.com"
_URL = f"https://{_HOST}/a-/opaque_Id=s96-c"


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        [],
        "",
        "http://lh3.googleusercontent.com/a/id",
        "https://lh3.googleusercontent.com.invalid/a/id",
        "https://lh3.googleusercontent.com@localhost/a/id",
        "https://lh3.googleusercontent.com/a/../id",
        "https://lh3.googleusercontent.com/a/%2Fid",
        _URL + "?secret=x",
        _URL + "#id",
        _URL + "\n",
        _URL + "/other",
        _URL + "x" * 600,
    ],
)
async def test_bad_picture_never_resolves(monkeypatch, value):
    calls = []

    async def resolve(host):
        calls.append(host)
        return []

    monkeypatch.setattr(photos, "_resolve", resolve)
    assert photos.google_photo_url({"picture": value}) is None
    assert await photos.download_google_portrait(value) is None
    assert not calls


@pytest.mark.parametrize("status", [200, 302, 404])
async def test_google_photo_uses_only_pinned_anonymous_get(monkeypatch, status):
    assert photos.google_photo_url({"picture": f"https://{_HOST}/a/id"}) == f"https://{_HOST}/a/id"
    assert photos.google_photo_url({"picture": _URL}) == _URL
    raw = io.BytesIO()
    Image.new("RGB", (240, 120), "blue").save(raw, "JPEG")
    body = raw.getvalue()
    stream = io.BytesIO(
        f"HTTP/1.1 {status} Response\r\nLocation: https://example.org/\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    calls = []
    requests = []

    class Wire:
        def write(self, data):
            requests.append(data)

        async def drain(self):
            pass

        async def read(self, size):
            return stream.read(size)

        def close(self):
            calls.append("closed")

        async def wait_closed(self):
            pass

    async def resolve(host):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    async def connect(host, port, *, _server_hostname):
        calls.append((host, port, _server_hostname))
        return Wire(), Wire()

    monkeypatch.setattr(photos, "_resolve", resolve)
    monkeypatch.setattr(photos, "_open_tls_to_ip", connect)
    result = await photos.download_google_portrait(_URL)
    assert calls == [_HOST, ("93.184.216.34", 443, _HOST), "closed"]
    (request,) = requests
    assert request.startswith(b"GET /a-/opaque_Id=s96-c HTTP/1.1\r\n")
    assert b"host: lh3.googleusercontent.com\r\n" in request.lower()
    assert not any(header in request.lower() for header in (b"authorization", b"cookie", b"referer"))
    if status == 200:
        assert result.content_type == "image/png"
        assert Image.open(io.BytesIO(result.data)).size == (200, 100)
    else:
        assert result is None
