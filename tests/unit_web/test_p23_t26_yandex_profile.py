"""Yandex ID consent, data minimization and fixed portrait transport, offline only."""

import io
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from app.services.account.avatar import MAX_AVATAR_BYTES
from app.services.auth import social_login, yandex_profile


@pytest.mark.parametrize("consent,echo", [(False, False), (True, False), (True, True)])
async def test_authorization_consent_controls_request_and_projection(monkeypatch, consent, echo):
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "test-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "test-secret")
    store = social_login.SocialAuthStateStore()
    start = social_login.start_social_auth(
        provider_id="yandex", browser_session_id="browser", store=store, import_profile=consent
    )
    query = parse_qs(urlsplit(start).query)
    assert query["scope"] == ["login:email login:info login:avatar" if consent else "login:email"]

    def respond(request):
        if request.url.host == "oauth.yandex.ru":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        assert request.url.host == "login.yandex.ru" and request.headers["authorization"] == "OAuth synthetic-access"
        return httpx.Response(
            200,
            json={
                "client_id": "test-client",
                "id": "12345",
                "default_email": "synthetic@example.com",
                "login": "synthetic",
                "display_name": "test-secret" if echo else " \u202eИван\t Яковлев  ",
                "is_avatar_empty": False,
                "default_avatar_id": "789/synthetic-access" if echo else "789/portrait_1",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        identity, pending = await social_login.exchange_social_identity(
            provider_id="yandex",
            browser_session_id="browser",
            state=query["state"][0],
            code="test-code",
            cancelled=False,
            store=store,
            http_client=client,
            resolver=lambda _, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
        )
    assert pending.import_profile is consent
    assert identity.display_name == ("Иван Яковлев" if consent and not echo else "")
    assert identity.avatar_id == ("789/portrait_1" if consent and not echo else None)
    assert "portrait_1" not in repr(identity) and "Яковлев" not in repr(identity)


def test_public_name_fallback_and_empty_portrait():
    assert yandex_profile.profile_name({"display_name": "<script>", "real_name": "Иван\x00 Иванов"}) == "Иван Иванов"
    assert (
        yandex_profile.profile_name({"display_name": "u@example.com", "first_name": "Лев", "last_name": "Толстой"})
        == "Лев Толстой"
    )
    assert yandex_profile.profile_name({"real_name": "я" * 100}) == "я" * 80
    assert yandex_profile.profile_name({"display_name": [], "login": "username", "real_name": None}) == ""
    for empty in (None, True, 0, "false"):
        assert yandex_profile.avatar_id({"default_avatar_id": "123", "is_avatar_empty": empty}) is None


@pytest.mark.parametrize(
    "value",
    [None, 1, "", "../123", "123/a?x", "123/%2Fabc", "123/../../x", "https://example.org", "1/a\n", "1/" + "z" * 129],
)
async def test_reject_untrusted_portrait_id_before_dns(monkeypatch, value):
    async def forbidden():
        pytest.fail("untrusted identifier reached network")

    monkeypatch.setattr(yandex_profile, "_open", forbidden)
    assert yandex_profile.avatar_id({"default_avatar_id": value, "is_avatar_empty": False}) is None
    assert await yandex_profile.download_portrait(value) is None


@pytest.mark.parametrize("failure", ["", "redirect", "oversize", "timeout", "svg", "mixed-dns"])
async def test_fixed_avatar_get_and_optional_failure(monkeypatch, caplog, failure):
    raw = io.BytesIO()
    Image.new("RGB", (240, 180), "red").save(raw, "PNG")
    body = b"<svg/>" if failure == "svg" else raw.getvalue()
    status = b"302 Found\r\nLocation: https://example.org/" if failure == "redirect" else b"200 OK"
    length = MAX_AVATAR_BYTES + 1 if failure == "oversize" else len(body)
    response = io.BytesIO(b"HTTP/1.1 " + status + f"\r\nContent-Length: {length}\r\n\r\n".encode() + body)
    requests = []
    hosts = []
    closed = []
    connections = []

    class Wire:
        def write(self, data):
            requests.append(data)

        async def drain(self):
            pass

        async def read(self, size):
            if failure == "timeout":
                raise TimeoutError("987/private-portrait")
            return response.read(size)

        def close(self):
            closed.append(True)

        async def wait_closed(self):
            pass

    async def resolve(host):
        hosts.append(host)
        ips = ["93.184.216.34"]
        if failure == "mixed-dns":
            ips.append("127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]

    async def connect(host, port, *, _server_hostname):
        connections.append((host, port, _server_hostname))
        return Wire(), Wire()

    monkeypatch.setattr(yandex_profile, "_resolve", resolve)
    monkeypatch.setattr(yandex_profile, "_open_tls_to_ip", connect)
    portrait = await yandex_profile.download_portrait("987/private-portrait")
    assert "private-portrait" not in caplog.text
    assert hosts == ["avatars.yandex.net"]
    if failure == "mixed-dns":
        assert portrait is None and not connections
        return
    assert connections == [("93.184.216.34", 443, "avatars.yandex.net")]
    assert closed == [True] and len(requests) == 1
    wire = requests[0].lower()
    assert wire.startswith(b"get /get-yapic/987/private-portrait/islands-200 http/1.1\r\n")
    assert b"host: avatars.yandex.net\r\n" in wire
    assert not any(name in wire for name in (b"authorization", b"cookie", b"referer"))
    if failure:
        assert portrait is None
    else:
        assert portrait.content_type == "image/png"
        assert Image.open(io.BytesIO(portrait.data)).size == (200, 150)
