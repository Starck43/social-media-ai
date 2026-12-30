"""Google ID-token verification and separation of code and widget grants."""

import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.services.auth import social_login as login
from app.services.auth.google_identity import exchange_google_widget
from tests.shared.google_widget import google_widget  # noqa: F401


def _config(store, provider="google"):
    return login.start_social_auth(provider_id=provider, browser_session_id="browser", widget=True, store=store)


async def _exchange(store, state, credential, browser="browser"):
    return await exchange_google_widget(browser_session_id=browser, state=state, credential=credential, store=store)


async def test_google_valid_signature_one_use_and_anonymous_fixed_key_request(google_widget, caplog):
    store = login.SocialAuthStateStore()
    for issuer in ("accounts.google.com", "https://accounts.google.com"):
        config = _config(store)
        assert set(config) == {"provider_id", "client_id", "state", "nonce"}
        assert config["state"] != config["nonce"]
        token = google_widget.sign(config["nonce"], iss=issuer, azp=config["client_id"])
        identity, pending = await _exchange(store, config["state"], token)
        assert identity.subject == "test-subject" and identity.email == "synthetic@example.com"
        assert identity.display_name == "Лев Яковлев" and pending.widget
        with pytest.raises(login.SocialAuthError, match="invalid_state"):
            await _exchange(store, config["state"], token)
        assert token not in caplog.text
    assert google_widget.hosts == ["www.googleapis.com"]
    assert google_widget.connections == [("93.184.216.34", 443, "www.googleapis.com")]
    (request,) = google_widget.requests
    assert request.startswith(b"GET /oauth2/v3/certs HTTP/1.1\r\n")
    assert b"host: www.googleapis.com\r\n" in request.lower()
    assert not any(key in request.lower() for key in (b"authorization", b"cookie", b"referer", b"client_secret"))


@pytest.mark.parametrize(
    "scenario",
    [
        "aud",
        "azp",
        "iss",
        "sub",
        "iat",
        "stale",
        "exp",
        "email_verified",
        "email",
        "nonce",
        "kid",
        "signature",
        "redirect",
        "jku",
        "alg",
    ],
)
async def test_bad_google_proof_fails_closed_without_replay(google_widget, scenario):
    store = login.SocialAuthStateStore()
    config = _config(store)
    changes = {
        "aud": {"aud": "other"},
        "azp": {"azp": "other"},
        "iss": {"iss": "https://other.example"},
        "sub": {"sub": ""},
        "iat": {"iat": int(time.time()) + 600},
        "stale": {"iat": int(time.time()) - 3600},
        "exp": {"exp": int(time.time()) - 1},
        "email_verified": {"email_verified": "true"},
        "email": {"email": "invalid"},
        "kid": {"headers": {"kid": "wrong"}},
        "jku": {"headers": {"jku": "https://example.com/keys"}},
    }
    if scenario == "signature":
        changes[scenario] = {"signing_key": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
    if scenario == "redirect":
        google_widget.status = 302
    token = google_widget.sign("other" if scenario == "nonce" else config["nonce"], **changes.get(scenario, {}))
    if scenario == "alg":
        token = "eyJhbGciOiJub25lIiwia2lkIjoiZml4dHVyZS1rZXkifQ.e30."
    with pytest.raises(login.SocialAuthError, match="invalid_credential"):
        await _exchange(store, config["state"], token)
    with pytest.raises(login.SocialAuthError, match="invalid_state"):
        await _exchange(store, config["state"], google_widget.sign(config["nonce"]))
    if scenario in ("jku", "alg"):
        assert not google_widget.hosts


async def test_cross_browser_expiry_and_cross_channel_rejected_before_google_io(google_widget):
    store = login.SocialAuthStateStore()
    config = _config(store)
    with pytest.raises(login.SocialAuthError, match="invalid_state"):
        await _exchange(store, config["state"], google_widget.sign(config["nonce"]), "foreign")
    config = _config(store)
    with pytest.raises(login.SocialAuthError, match="invalid_state"):
        await login.exchange_social_identity(
            provider_id="google",
            browser_session_id="browser",
            state=config["state"],
            code="synthetic-code",
            cancelled=False,
            store=store,
        )
    url = login.start_social_auth(provider_id="google", browser_session_id="browser", store=store)
    with pytest.raises(login.SocialAuthError, match="invalid_state"):
        await _exchange(store, parse_qs(urlsplit(url).query)["state"][0], "invalid")
    expired = store.issue(
        provider_id="google",
        browser_session_id="browser",
        redirect_uri="",
        widget=True,
        now=datetime.now(UTC) - timedelta(seconds=301),
    )
    with pytest.raises(login.SocialAuthError, match="state_expired"):
        await _exchange(store, expired.state_token, "invalid")
    assert not google_widget.hosts


def test_yandex_widget_uses_code_and_pkce_without_exposing_verifier(google_widget):
    store = login.SocialAuthStateStore()
    config = _config(store, "yandex")
    params = config["params"]
    pending = store.consume(config["state"], provider_id="yandex", browser_session_id="browser")
    assert params["response_type"] == "code" and params["code_challenge_method"] == "S256"
    assert params["code_challenge"] == pending.code_challenge and params["state"] == pending.state_token
    assert params["redirect_uri"] == "https://testserver/web/auth/oauth/yandex/callback"
    assert params["scope"] == "login:email login:info login:avatar" and pending.widget
    assert pending.code_verifier not in str(config) and "yandex-test-secret" not in str(config)


@pytest.mark.parametrize("declared", ["20481", None, "8"], ids=["declared", "streamed", "understated"])
async def test_google_credential_stops_oversized_body_before_parsing(declared):
    import httpx
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware

    from app.web.auth import router

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-session")
    app.include_router(router, prefix="/web")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if declared is not None:
        headers["Content-Length"] = declared

    async def body():
        if declared == "20481":
            pytest.fail("declared oversized form was read")
        yield b"credential=" + b"a" * (10240 - len(b"credential="))
        yield b"b" * 10241
        pytest.fail("continued reading past the credential form limit")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as client:
        response = await client.post("/web/auth/oauth/google/credential", headers=headers, content=body())
    assert response.status_code == 413 and not response.content
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    "site, sdk, expected",
    [
        ("http://localhost", "", "http://127.0.0.1"),
        ("https://app.test", "https://id.test", "https://id.test"),
        ("https://app.test", "https://app.test:8443", None),
        ("https://app.test", "http://id.test", None),
        ("https://app.test", "https://id.test/path", None),
        ("https://app.test", "https://evil.test; script-src *", None),
        ("https://app.test", "", None),
    ],
)
def test_widget_requires_a_separate_host(monkeypatch, site, sdk, expected):
    monkeypatch.setattr(login.settings, "PUBLIC_BASE_URL", site)
    monkeypatch.setattr(login.settings, "SOCIAL_WIDGET_ORIGIN", sdk)
    assert login.widget_origins() == ((site, expected) if expected else None)


async def test_sdk_document_only_on_widget_host(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.web.auth import router

    monkeypatch.setattr(login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(login.settings, "SOCIAL_WIDGET_ORIGIN", "")
    app = FastAPI()
    app.include_router(router, prefix="/web")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        assert (await client.get("http://localhost/web/auth/widget-frame")).status_code == 404
        response = await client.get("http://127.0.0.1/web/auth/widget-frame")
        assert response.status_code == 200
        assert "frame-ancestors http://localhost;" in response.headers["content-security-policy"]
        assert 'data-app-origin="http://localhost"' in response.text
        assert 'data-widget-origin="http://127.0.0.1"' in response.text
