import base64
import hashlib
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.ops import yandex_disk_consent as consent

TOKEN = "synthetic-test-oauth-token"
CALLBACK = "/yandex/callback?code=one-time-code&state=expected-state"


class FakeBrowserConnection:
    def __init__(self, raw):
        self.input = BytesIO(raw)
        self.output = bytearray()

    def makefile(self, mode, _size):
        assert mode == "rb"
        return self.input

    def sendall(self, body):
        self.output.extend(body)


@pytest.fixture
def flow(monkeypatch):
    server = SimpleNamespace(
        state="expected-state",
        client_id="test-client",
        client_secret="fake-secret",
        verifier="test-verifier",
        browser="browser-cookie",
        confirmation="confirmation-nonce",
        code=None,
        result=None,
    )
    exchanged, probes = [], []

    async def exchange(**arguments):
        exchanged.append(arguments)
        return {"access_token": TOKEN}

    monkeypatch.setattr(consent, "exchange_yandex_code", exchange)
    monkeypatch.setattr(consent, "probe", probes.append)

    def browser(path, *, body=None, **extras):
        headers = {"Host": consent.HOST}
        if body is not None:
            headers.update(
                {
                    "Origin": consent.ORIGIN,
                    "Cookie": "other=value; p23_browser=browser-cookie",
                    "Content-Length": str(len(body)),
                    "Content-Type": "application/x-www-form-urlencoded",
                }
            )
        headers.update(extras)
        method = "GET" if body is None else "POST"
        raw_headers = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        connection = FakeBrowserConnection(f"{method} {path} HTTP/1.1\r\n{raw_headers}\r\n{body or ''}".encode())
        consent.ConsentHandler(connection, ("127.0.0.1", 12345), server)
        return connection.output.decode("utf-8")

    return server, browser, exchanged, probes


def test_authorization_requests_exact_scope_and_pkce():
    verifier = "test-verifier"
    url = urlsplit(consent.authorization_url("test-client", "test-state", verifier))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert url.scheme == "https" and url.netloc == "oauth.yandex.ru" and url.path == "/authorize"
    assert parse_qs(url.query) == {
        "response_type": ["code"],
        "client_id": ["test-client"],
        "redirect_uri": ["http://localhost:18765/yandex/callback"],
        "scope": ["cloud_api:disk.read cloud_api:disk.write"],
        "force_confirm": ["yes"],
        "state": ["test-state"],
        "code_challenge": [challenge],
        "code_challenge_method": ["S256"],
    }


@pytest.mark.parametrize("status, registered", [(200, True), (200, False), (302, True), (404, False)])
def test_preflight_requires_exact_callback(monkeypatch, status, registered):
    def lookup(host, method, url, *, metadata):
        assert (host, method, url, metadata) == ("oauth.yandex.ru", "GET", "/client/test-client/info", True)
        callback = consent.REDIRECT_URI if registered else consent.REDIRECT_URI + "/"
        return status, {
            "id": "test-client",
            "callback": f"https://other.example/callback {callback}",
            "scope": consent.SCOPES.split(),
        }

    monkeypatch.setattr(consent, "request", lookup)
    if status == 200 and registered:
        assert consent.check_registration("test-client") is True
    else:
        with pytest.raises(consent.ProbeError, match="не подтвердил регистрацию"):
            consent.check_registration("test-client")


def test_get_never_exchanges_or_writes_and_valid_post_is_single_use(flow, capsys):
    server, browser, exchanged, probes = flow
    callback = browser(CALLBACK)
    assert "303 See Other" in callback
    assert "Location: /confirm" in callback and "one-time-code" not in callback
    page = browser("/confirm", Cookie="p23_browser=browser-cookie")
    assert "Referrer-Policy: no-referrer" in callback
    assert "Referrer-Policy: same-origin" in page
    assert "200 OK" in page
    for text in ("по всему Диску", "/AI Assistant", "пустой папке", 'method="post"', "Разрешить запись"):
        assert text in page
    assert "confirmation-nonce" in page and "confirmation-nonce" not in callback
    assert "404 Not Found" in browser(CALLBACK)
    assert not exchanged and not probes
    result = browser("/confirm", body="confirmation=confirmation-nonce")
    assert "HTTP 409" in result
    assert "400 Bad Request" in browser("/confirm", body="confirmation=confirmation-nonce")
    assert server.result == 0
    assert exchanged == [
        {
            "code": "one-time-code",
            "verifier": "test-verifier",
            "client_id": "test-client",
            "client_secret": "fake-secret",
        }
    ]
    assert probes == [TOKEN]
    assert TOKEN not in result and not capsys.readouterr().err


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        (CALLBACK, {"Host": "other.example"}),
        (CALLBACK + "&state=expected-state", {}),
        ("/yandex/callback?code=one-time-code&state=wrong", {}),
    ],
)
def test_rejects_callback_with_untrusted_host_or_state(flow, path, headers):
    server, browser, exchanged, probes = flow
    assert "400 Bad Request" in browser(path, **headers)
    assert server.code is None and server.state == "expected-state"
    assert not exchanged and not probes


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        ("confirmation=confirmation-nonce", {"Host": "127.0.0.1:18765"}),
        ("confirmation=confirmation-nonce", {"Origin": "https://other.example"}),
        ("confirmation=confirmation-nonce", {"Cookie": "p23_browser=wrong"}),
        ("confirmation=confirmation-nonce", {"Transfer-Encoding": "chunked"}),
        ("confirmation=wrong", {}),
    ],
)
def test_post_requires_browser_origin_and_nonce(flow, body, headers):
    server, browser, exchanged, probes = flow
    browser(CALLBACK)
    assert "400 Bad Request" in browser("/confirm", body=body, **headers)
    assert server.code == "one-time-code"
    assert not exchanged and not probes


def test_excludes_extra_oauth_scope_without_logging_token(flow, monkeypatch, capsys):
    server, browser, _, probes = flow

    async def exchange(**_arguments):
        return {"access_token": TOKEN, "scope": f"{consent.SCOPES} other:scope"}

    monkeypatch.setattr(consent, "exchange_yandex_code", exchange)
    browser(CALLBACK)
    result = browser("/confirm", body="confirmation=confirmation-nonce")
    assert not probes and server.result == 1
    assert TOKEN not in result and TOKEN not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("default", "scopes", "expected"),
    [
        (consent.WEB_REDIRECT_URI, consent.SCOPES.split(), False),
        (consent.WEB_REDIRECT_URI + "/", consent.SCOPES.split(), None),
        (consent.WEB_REDIRECT_URI + " https://other.example/callback", consent.SCOPES.split(), None),
        (consent.WEB_REDIRECT_URI, ["cloud_api:disk.read"], None),
    ],
)
def test_preflight_fallback_requires_exact_original_web_default_and_scopes(monkeypatch, default, scopes, expected):
    def lookup(_host, _method, _url, *, metadata):
        return 200, {"id": "test-client", "callback": default, "scope": scopes}

    monkeypatch.setattr(consent, "request", lookup)
    if expected is None:
        with pytest.raises(consent.ProbeError):
            consent.check_registration("test-client")
    else:
        assert consent.check_registration("test-client") is expected


@pytest.mark.parametrize("operator_input, allowed", [("", False), (consent.REDIRECT_URI, True)])
def test_unlisted_callback_requires_explicit_operator_confirmation(monkeypatch, operator_input, allowed):
    import sys

    settings = SimpleNamespace(
        YANDEX_DISK_CLIENT_ID="test-client",
        YANDEX_DISK_CLIENT_SECRET=SimpleNamespace(get_secret_value=lambda: "fake-secret"),
    )
    monkeypatch.setitem(sys.modules, "app.core.config", SimpleNamespace(settings=settings))
    monkeypatch.setattr(sys, "argv", ["yandex_disk_consent.py"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    monkeypatch.setattr(consent, "check_registration", lambda _client: False)
    monkeypatch.setattr("builtins.input", lambda _prompt: operator_input)
    entered = []

    def listener(*_args):
        entered.append(True)
        raise consent.ProbeError("Synthetic stop before any listener or browser.")

    monkeypatch.setattr(consent, "ConsentServer", listener)
    assert consent.main() == 1
    assert bool(entered) is allowed
