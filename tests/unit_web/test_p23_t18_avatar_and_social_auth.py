"""Isolated unit and route-flow tests for P23-T18:
account portrait upload (raster + sanitized SVG) and Google / Yandex ID OAuth 2.0 sign-in/registration.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.account import avatar as avatar_mod

ROOT = Path(__file__).resolve().parents[2]

REAL_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
REAL_JPEG_MIN = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00" + bytes([16] * 64) + b"\xff\xd9"
)
REAL_SVG_LOGO = (
    b"<!-- Exported from Figma -->\n"
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<defs><linearGradient id="g1"><stop offset="0%" stop-color="#06b6d4"/></linearGradient></defs>'
    b'<circle cx="32" cy="32" r="28" fill="url(#g1)"/>'
    b'<path d="M16 32h32" stroke="#ffffff" stroke-width="4"/>'
    b"</svg>"
)


# ---------------------------------------------------------------- avatar ----


@pytest.mark.parametrize(
    ("payload", "expected_mime"),
    [
        (REAL_PNG_1X1, "image/png"),
        (REAL_JPEG_MIN, "image/jpeg"),
        (b"GIF89a\x01\x00\x01\x00", "image/gif"),
        (b"RIFF\x18\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", "image/avif"),
        (b"BM\x36\x00\x00\x00", "image/bmp"),
        (b"\x00\x00\x01\x00\x01\x00", "image/x-icon"),
    ],
)
def test_validate_avatar_accepts_supported_raster_formats(payload: bytes, expected_mime: str):
    result = avatar_mod.validate_and_sanitize_avatar(payload)
    assert result.content_type == expected_mime
    assert result.data == payload
    assert len(result.etag) == 16


def test_validate_avatar_enforces_exact_512kib_boundary():
    exact = REAL_PNG_1X1 + b"\x00" * (avatar_mod.MAX_AVATAR_BYTES - len(REAL_PNG_1X1))
    assert len(exact) == 512 * 1024
    ok = avatar_mod.validate_and_sanitize_avatar(exact)
    assert ok.content_type == "image/png"
    assert len(ok.data) == 512 * 1024

    over = exact + b"\x00"
    assert len(over) == 512 * 1024 + 1
    with pytest.raises(avatar_mod.AvatarValidationError) as exc:
        avatar_mod.validate_and_sanitize_avatar(over)
    assert exc.value.code == "file_too_large"


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        (b"", "empty_file"),
        (b"A" * (avatar_mod.MAX_AVATAR_BYTES + 1), "file_too_large"),
        (b"<html><body><script>alert(1)</script></body></html>", "unsupported_format"),
        (b"plain text file", "unsupported_format"),
    ],
)
def test_validate_avatar_rejects_invalid_or_oversized_files(payload: bytes, expected_code: str):
    with pytest.raises(avatar_mod.AvatarValidationError) as exc:
        avatar_mod.validate_and_sanitize_avatar(payload)
    assert exc.value.code == expected_code


def test_sanitize_svg_preserves_safe_vector_and_leading_comment():
    result = avatar_mod.validate_and_sanitize_avatar(REAL_SVG_LOGO)
    assert result.content_type == "image/svg+xml"
    text = result.data.decode("utf-8")
    assert 'xmlns="http://www.w3.org/2000/svg"' in text
    assert 'viewBox="0 0 64 64"' in text
    assert "linearGradient" in text
    assert 'fill="url(#g1)"' in text
    assert "Figma" not in text


def test_sanitize_svg_strips_xss_vectors_and_external_refs():
    raw = (
        b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" onload="alert(1)">'
        b"<script>alert(1)</script>"
        b'<foreignObject width="100" height="100"><body xmlns="http://www.w3.org/1999/xhtml"><iframe src="https://evil.example"/></body></foreignObject>'
        b"<style>@import url('https://evil.example/x.css');</style>"
        b'<a href="javascript:alert(1)"><rect width="10" height="10"/></a>'
        b'<use xlink:href="https://evil.example/sprite.svg#x"/>'
        b'<use xlink:href="#safeIcon"/>'
        b'<circle cx="10" cy="10" r="8" onclick="evil()" style="fill:#0ea5e9; background:url(https://evil.example/p.png); stroke:\\75 rl(#x)"/>'
        b'<rect width="8" height="8" style="fill:#0ea5e9; opacity:0.9"/>'
        b"</svg>"
    )
    result = avatar_mod.validate_and_sanitize_avatar(raw)
    text = result.data.decode("utf-8")
    for forbidden in ("<script", "onload", "onclick", "foreignobject", "iframe", "javascript:", "evil.example", "<style", "\\"):
        assert forbidden not in text.lower()
    assert 'href="#safeIcon"' in text
    assert "fill:#0ea5e9;opacity:0.9" in text


@pytest.mark.parametrize(
    "raw",
    [
        b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg>&xxe;</svg>',
        b'<?xml version="1.0"?><?xml-stylesheet type="text/xsl" href="https://evil.example/x.xsl"?><svg/>',
    ],
)
def test_sanitize_svg_rejects_doctype_entity_and_xml_stylesheet(raw: bytes):
    with pytest.raises(avatar_mod.AvatarValidationError) as exc:
        avatar_mod.validate_and_sanitize_avatar(raw)
    assert exc.value.code == "unsafe_svg"


def test_sanitize_svg_rejects_excessive_use_amplification():
    uses = b"".join(b'<use href="#a"/>' for _ in range(avatar_mod.MAX_SVG_USE_ELEMENTS + 1))
    raw = b'<svg xmlns="http://www.w3.org/2000/svg"><defs><g id="a"><circle r="1"/></g></defs>' + uses + b"</svg>"
    with pytest.raises(avatar_mod.AvatarValidationError) as exc:
        avatar_mod.validate_and_sanitize_avatar(raw)
    assert exc.value.code == "svg_too_complex"


def test_avatar_response_headers_enforce_nosniff_and_svg_sandbox():
    svg_headers = avatar_mod.avatar_response_headers("image/svg+xml", "abcd1234abcd1234")
    assert svg_headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in svg_headers["Content-Security-Policy"]
    assert "default-src 'none'" in svg_headers["Content-Security-Policy"]
    assert svg_headers["ETag"] == '"abcd1234abcd1234"'

    png_headers = avatar_mod.avatar_response_headers("image/png", "1111222233334444")
    assert png_headers["X-Content-Type-Options"] == "nosniff"
    assert png_headers["Content-Security-Policy"] == "default-src 'none'"


def test_avatar_route_lifecycle_upload_display_replace_and_reset(monkeypatch):
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from app.web import settings as web_settings

    stored = {"avatar_data": None, "avatar_content_type": None, "avatar_etag": None}

    class _FakeUpload:
        def __init__(self, payload: bytes):
            self._payload = payload
            self.closed = False

        async def read(self, n: int = -1) -> bytes:
            return self._payload[:n] if n >= 0 else self._payload

        async def close(self) -> None:
            self.closed = True

    class _FakeSession:
        @asynccontextmanager
        async def begin(self):
            yield

        async def execute(self, stmt):
            params = stmt.compile().params
            stored["avatar_data"] = params["avatar_data"]
            stored["avatar_content_type"] = params["avatar_content_type"]
            stored["avatar_etag"] = params["avatar_etag"]

    @asynccontextmanager
    async def _fake_session_maker():
        yield _FakeSession()

    monkeypatch.setattr("app.core.database.async_session_maker", _fake_session_maker)

    def _make_request(*, form_data=None, headers=None):
        user = NS(
            id=42,
            username="alex",
            is_active=True,
            avatar_data=stored["avatar_data"],
            avatar_content_type=stored["avatar_content_type"],
            avatar_etag=stored["avatar_etag"],
        )
        req = NS(
            state=NS(web_user=user),
            session={"_csrf": "csrf-tok", "_flashes": []},
            headers=headers or {},
        )

        async def _form():
            return form_data or {}

        req.form = _form
        return req

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.globals["icon"] = lambda name, cls="": ""
    env.globals["url_for"] = lambda name, path="": f"/static/{path}"
    env.globals["static_v"] = lambda path="": f"/static/{path}"
    shell_tpl = env.get_template("web/_shell_nav.html")
    base_ctx = dict(
        menu_id="desktop",
        nav=[],
        section="",
        workspaces=[],
        tenant=None,
        csrf="csrf-tok",
        perms=NS(can_open_chat=False, is_platform_admin=False),
    )

    async def _run():
        # 1. Existing user without avatar -> 404 on endpoint, initials in sidebar
        r_missing = await web_settings.account_avatar_get(_make_request())
        assert r_missing.status_code == 404
        html_initial = shell_tpl.render(user=NS(username="alex", avatar_etag=stored["avatar_etag"], has_admin_access=lambda: False), **base_ctx)
        assert "AL" in html_initial
        assert "/web/settings/account/avatar" not in html_initial

        # 2. Upload real PNG -> stored, served with nosniff + ETag, displayed in sidebar
        up_png = _FakeUpload(REAL_PNG_1X1)
        r_up1 = await web_settings.account_avatar_upload(
            _make_request(form_data={"_csrf": "csrf-tok", "avatar": up_png})
        )
        assert r_up1.status_code == 303
        assert up_png.closed is True
        etag_png = stored["avatar_etag"]
        assert stored["avatar_content_type"] == "image/png" and etag_png

        r_get1 = await web_settings.account_avatar_get(_make_request())
        assert r_get1.status_code == 200
        assert r_get1.body == REAL_PNG_1X1
        assert r_get1.headers["x-content-type-options"] == "nosniff"
        assert r_get1.headers["etag"] == f'"{etag_png}"'

        # Conditional GET returns 304 Not Modified
        r_304 = await web_settings.account_avatar_get(_make_request(headers={"if-none-match": f'"{etag_png}"'}))
        assert r_304.status_code == 304

        html_png = shell_tpl.render(user=NS(username="alex", avatar_etag=etag_png, has_admin_access=lambda: False), **base_ctx)
        assert f'/web/settings/account/avatar?v={etag_png}' in html_png

        # 3. Replace with SVG -> ETag changes (cache refresh) & SVG served with sandbox CSP
        up_svg = _FakeUpload(REAL_SVG_LOGO)
        r_up2 = await web_settings.account_avatar_upload(
            _make_request(form_data={"_csrf": "csrf-tok", "avatar": up_svg})
        )
        assert r_up2.status_code == 303
        etag_svg = stored["avatar_etag"]
        assert etag_svg != etag_png
        assert stored["avatar_content_type"] == "image/svg+xml"

        r_get2 = await web_settings.account_avatar_get(_make_request())
        assert r_get2.status_code == 200
        assert "sandbox" in r_get2.headers["content-security-policy"]
        html_svg = shell_tpl.render(user=NS(username="alex", avatar_etag=etag_svg, has_admin_access=lambda: False), **base_ctx)
        assert f'/web/settings/account/avatar?v={etag_svg}' in html_svg

        # 4. Unsafe SVG rejected without overwriting existing avatar
        up_bad = _FakeUpload(b'<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg>&x;</svg>')
        r_bad = await web_settings.account_avatar_upload(
            _make_request(form_data={"_csrf": "csrf-tok", "avatar": up_bad})
        )
        assert r_bad.status_code == 303
        assert stored["avatar_etag"] == etag_svg

        # 5. Reset back to initials
        r_del = await web_settings.account_avatar_delete(_make_request(), token="csrf-tok")
        assert r_del.status_code == 303
        assert stored["avatar_data"] is None and stored["avatar_etag"] is None
        html_reset = shell_tpl.render(user=NS(username="alex", avatar_etag=stored["avatar_etag"], has_admin_access=lambda: False), **base_ctx)
        assert "AL" in html_reset
        assert "/web/settings/account/avatar" not in html_reset

    asyncio.run(_run())


# ------------------------------------------------------------ social auth ----


def test_social_auth_credential_pair_selection_and_minimal_yandex_scope(monkeypatch):
    from app.services.auth import social_login

    assert social_login.SOCIAL_AUTH_SPECS["yandex"].scope == "login:email"

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "disk-id")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "disk-secret")

    # Both YANDEX_AUTH_* blank -> falls back to Disk pair
    assert social_login.yandex_auth_configured() is True
    assert social_login.google_auth_configured() is False

    # Partial YANDEX_AUTH_CLIENT_ID without secret -> MUST NOT mix with Disk secret!
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "auth-only-id")
    assert social_login.yandex_auth_configured() is False

    # Partial YANDEX_AUTH_CLIENT_SECRET without ID -> MUST NOT mix with Disk ID!
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "auth-only-secret")
    assert social_login.yandex_auth_configured() is False

    # Full YANDEX_AUTH_* pair -> uses dedicated auth pair
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "auth-id")
    assert social_login.yandex_auth_configured() is True

    # Partial Google pair -> False; full Google pair -> True
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "g-id")
    assert social_login.google_auth_configured() is False
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "g-secret")
    assert social_login.google_auth_configured() is True


def test_social_auth_state_store_single_use_binding_and_pkce():
    from app.services.auth.social_login import SocialAuthError, SocialAuthStateStore

    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    store = SocialAuthStateStore()
    pending = store.issue(
        provider_id="google",
        browser_session_id="browser-session-a",
        redirect_uri="http://localhost/web/auth/oauth/google/callback",
        next_target="/web/settings",
        mode="login",
        now=t0,
    )
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(pending.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert pending.code_challenge == expected_challenge

    # Wrong browser session fails
    with pytest.raises(SocialAuthError):
        store.consume(pending.state_token, provider_id="google", browser_session_id="browser-session-b", now=t0)

    # Fresh token consumes cleanly once, then replay fails
    pending2 = store.issue(
        provider_id="yandex",
        browser_session_id="browser-session-a",
        redirect_uri="http://localhost/web/auth/oauth/yandex/callback",
        next_target=None,
        mode="register",
        now=t0,
    )
    consumed = store.consume(pending2.state_token, provider_id="yandex", browser_session_id="browser-session-a", now=t0)
    assert consumed.mode == "register"
    with pytest.raises(SocialAuthError):
        store.consume(pending2.state_token, provider_id="yandex", browser_session_id="browser-session-a", now=t0)

    # Expired state is rejected
    pending3 = store.issue(
        provider_id="google",
        browser_session_id="browser-session-a",
        redirect_uri="http://localhost/web/auth/oauth/google/callback",
        next_target=None,
        mode="login",
        now=t0,
    )
    with pytest.raises(SocialAuthError) as exc:
        store.consume(
            pending3.state_token,
            provider_id="google",
            browser_session_id="browser-session-a",
            now=t0 + timedelta(seconds=601),
        )
    assert exc.value.code == "state_expired"


def test_sanitize_username_base_handles_non_ascii_and_short_inputs():
    from app.services.auth.social_login import sanitize_username_base

    assert sanitize_username_base("Alice.Smith", "alice@example.com") == "alice.smith"
    assert sanitize_username_base("Иван", "ivan.petrov@yandex.ru") == "ivan.petrov"
    generated = sanitize_username_base("!", "a@b.ru")
    assert generated.startswith("user_") and len(generated) >= 8


def test_exchange_social_identity_google_and_yandex(monkeypatch):
    import httpx

    from app.services.auth import social_login

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "g-client")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "g-secret")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "y-disk-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "y-disk-secret")

    store = social_login.SocialAuthStateStore()
    resolver = lambda _host: ["93.184.216.34"]

    async def _run():
        # 1. Google with email_verified=False must be rejected
        auth_url = social_login.start_social_auth(
            provider_id="google",
            browser_session_id="sess-1",
            next_target="/web/settings",
            mode="login",
            store=store,
        )
        assert "accounts.google.com" in auth_url
        state_token = auth_url.split("state=")[1].split("&")[0]

        def _google_unverified(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": "tok-google"})
            return httpx.Response(200, json={"email": "u@gmail.com", "email_verified": False, "name": "Unverified"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_google_unverified)) as client:
            with pytest.raises(social_login.SocialAuthError) as exc:
                await social_login.exchange_social_identity(
                    provider_id="google",
                    browser_session_id="sess-1",
                    state=state_token,
                    code="code-123",
                    cancelled=False,
                    store=store,
                    http_client=client,
                    resolver=resolver,
                )
            assert exc.value.code == "email_not_verified"

        # 2. Google with email_verified=True succeeds
        auth_url2 = social_login.start_social_auth(
            provider_id="google",
            browser_session_id="sess-1",
            next_target="/web/settings",
            mode="login",
            store=store,
        )
        state_token2 = auth_url2.split("state=")[1].split("&")[0]

        def _google_verified(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": "tok-google-2"})
            return httpx.Response(200, json={"email": "User@Gmail.com", "email_verified": True, "given_name": "Alex"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_google_verified)) as client:
            identity, pending = await social_login.exchange_social_identity(
                provider_id="google",
                browser_session_id="sess-1",
                state=state_token2,
                code="code-456",
                cancelled=False,
                store=store,
                http_client=client,
                resolver=resolver,
            )
            assert identity.email == "user@gmail.com"
            assert identity.preferred_username == "alex"
            assert pending.next_target == "/web/settings"

        # 3. Yandex ID requests only login:email and accepts default_email
        y_url = social_login.start_social_auth(
            provider_id="yandex",
            browser_session_id="sess-2",
            mode="register",
            store=store,
        )
        assert "oauth.yandex.ru/authorize" in y_url
        assert "scope=login%3Aemail" in y_url
        assert "login%3Ainfo" not in y_url
        y_state = y_url.split("state=")[1].split("&")[0]

        def _yandex_ok(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth.yandex.ru":
                return httpx.Response(200, json={"access_token": "tok-ya"})
            assert request.headers.get("Authorization") == "OAuth tok-ya"
            return httpx.Response(200, json={"default_email": "ivan@yandex.ru", "login": "ivan"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_yandex_ok)) as client:
            identity, pending = await social_login.exchange_social_identity(
                provider_id="yandex",
                browser_session_id="sess-2",
                state=y_state,
                code="ya-code",
                cancelled=False,
                store=store,
                http_client=client,
                resolver=resolver,
            )
            assert identity.email == "ivan@yandex.ru"
            assert identity.preferred_username == "ivan"
            assert pending.mode == "register"

        # 4. Yandex ID without default_email is rejected (never fabricates login@yandex.ru)
        y_url2 = social_login.start_social_auth(
            provider_id="yandex",
            browser_session_id="sess-2",
            mode="login",
            store=store,
        )
        y_state2 = y_url2.split("state=")[1].split("&")[0]

        def _yandex_no_email(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth.yandex.ru":
                return httpx.Response(200, json={"access_token": "tok-ya-2"})
            return httpx.Response(200, json={"login": "phone_only_user"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_yandex_no_email)) as client:
            with pytest.raises(social_login.SocialAuthError) as exc:
                await social_login.exchange_social_identity(
                    provider_id="yandex",
                    browser_session_id="sess-2",
                    state=y_state2,
                    code="ya-code-2",
                    cancelled=False,
                    store=store,
                    http_client=client,
                    resolver=resolver,
                )
            assert exc.value.code == "email_unavailable"

    asyncio.run(_run())


def test_social_oauth_callback_route_existing_inactive_and_first_signin(monkeypatch):
    from app.services.auth.social_login import SocialAuthIdentity, SocialAuthPendingState
    from app.web import auth as web_auth

    class _QueryParams:
        def getlist(self, _k: str):
            return ["v"]

    def _make_req(session: dict | None = None):
        return NS(
            session=session if session is not None else {"_auth_oauth_browser": "browser-token-123456789012345678901234"},
            query_params=_QueryParams(),
            state=NS(web_user=None),
            url=NS(scheme="http"),
        )

    pending = SocialAuthPendingState(
        state_token="st-1",
        provider_id="google",
        browser_session_id="browser-token-123456789012345678901234",
        code_verifier="ver",
        code_challenge="chal",
        redirect_uri="http://localhost/web/auth/oauth/google/callback",
        next_target="/web/settings",
        mode="login",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    identity = SocialAuthIdentity(
        provider_id="google",
        email="alice@example.com",
        preferred_username="alice",
        display_name="Alice",
    )

    monkeypatch.setattr(
        "app.services.auth.social_login.exchange_social_identity",
        AsyncMock(return_value=(identity, pending)),
    )
    monkeypatch.setattr(web_auth, "create_tokens_pair", lambda subject: {"access_token": f"jwt-{subject}"})

    async def _run():
        # 1. Existing inactive user is rejected and never gets a session token
        class _InactiveSession:
            async def scalar(self, _stmt):
                return NS(id=7, is_active=False)

        @asynccontextmanager
        async def _inactive_maker():
            yield _InactiveSession()

        monkeypatch.setattr("app.core.database.async_session_maker", _inactive_maker)
        req_inactive = _make_req()
        resp_inactive = await web_auth.social_oauth_callback(req_inactive, "google", state="st-1", code="c1")
        assert resp_inactive.status_code == 303
        assert resp_inactive.headers["location"] == "/web/login"
        assert "token" not in req_inactive.session

        # 2. Existing active user with confirmed email signs in cleanly
        class _ActiveSession:
            async def scalar(self, _stmt):
                return NS(id=9, is_active=True)

        @asynccontextmanager
        async def _active_maker():
            yield _ActiveSession()

        monkeypatch.setattr("app.core.database.async_session_maker", _active_maker)
        req_active = _make_req()
        resp_active = await web_auth.social_oauth_callback(req_active, "google", state="st-1", code="c1")
        assert resp_active.status_code == 303
        assert resp_active.headers["location"] == "/web/settings"
        assert req_active.session["token"] == "jwt-9"
        assert "_auth_oauth_browser" not in req_active.session

        # 3. First sign-in creates one user + one personal workspace
        created_workspaces: list[tuple[int, str]] = []

        class _NewUserSession:
            async def scalar(self, _stmt):
                return None

            @asynccontextmanager
            async def begin(self):
                yield

        @asynccontextmanager
        async def _new_maker():
            yield _NewUserSession()

        async def _fake_create_user(**kwargs):
            return NS(id=55, username=kwargs["username"], email=kwargs["email"], is_active=True)

        async def _fake_create_workspace(user, name, *, session=None):
            created_workspaces.append((user.id, name))
            return 301

        monkeypatch.setattr("app.core.database.async_session_maker", _new_maker)
        monkeypatch.setattr(web_auth.Role.objects, "get", AsyncMock(return_value=NS(id=2)))
        monkeypatch.setattr(web_auth, "_unique_username", AsyncMock(return_value="alice"))
        monkeypatch.setattr(web_auth.User.objects, "create_user", _fake_create_user)
        monkeypatch.setattr(web_auth, "_create_workspace", _fake_create_workspace)
        monkeypatch.setattr(web_auth, "remember_workspace", lambda req, resp, uid, tid: resp)

        req_new = _make_req()
        resp_new = await web_auth.social_oauth_callback(req_new, "google", state="st-1", code="c1")
        assert resp_new.status_code == 303
        assert req_new.session["token"] == "jwt-55"
        assert created_workspaces == [(55, "Alice")]

    asyncio.run(_run())


# ----------------------------------------- middleware & template contracts ----


def test_middleware_constants_and_migration_0015_contract():
    tree = ast.parse((ROOT / "app/web/middleware.py").read_text(encoding="utf-8"))
    constants: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "PUBLIC_PATHS",
                    "ACCOUNT_SUMMARY_PATHS",
                    "PERSONAL_ACCOUNT_PATHS",
                }:
                    constants[target.id] = eval(compile(ast.Expression(node.value), "middleware", "eval"), constants)

    for p in (
        "/web/auth/oauth/google/start",
        "/web/auth/oauth/google/callback",
        "/web/auth/oauth/yandex/start",
        "/web/auth/oauth/yandex/callback",
    ):
        assert p in constants["PUBLIC_PATHS"]

    assert "/web/settings/account/avatar" in constants["ACCOUNT_SUMMARY_PATHS"]
    assert "/web/settings/account/avatar" in constants["PERSONAL_ACCOUNT_PATHS"]
    assert "/web/settings/account/avatar/delete" in constants["PERSONAL_ACCOUNT_PATHS"]

    mig_src = (ROOT / "migrations/current/0015_p23t18_user_avatar.py").read_text(encoding="utf-8")
    assert 'revision = "0015"' in mig_src
    assert 'down_revision = "0014"' in mig_src
    for col in ("avatar_data", "avatar_content_type", "avatar_etag"):
        assert col in mig_src


@pytest.mark.parametrize(
    ("google_on", "yandex_on"),
    [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
    ],
)
def test_login_and_register_routes_and_templates_provider_matrix(monkeypatch, google_on: bool, yandex_on: bool):
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from app.services.auth import social_login
    from app.web import auth as web_auth

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "g-id" if google_on else "")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "g-sec" if google_on else "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "y-id" if yandex_on else "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "y-sec" if yandex_on else "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "")

    rendered: list[tuple[str, dict]] = []
    monkeypatch.setattr(web_auth, "render", lambda req, tpl, **ctx: rendered.append((tpl, ctx)) or NS(status_code=200))

    req = NS(state=NS(web_user=None), query_params={}, session={})
    asyncio.run(web_auth.login_page(req))
    asyncio.run(web_auth.register_page(req))
    assert rendered[0][0] == "web/login.html"
    assert rendered[0][1]["google_auth_configured"] is google_on
    assert rendered[0][1]["yandex_auth_configured"] is yandex_on
    assert rendered[1][0] == "web/register.html"
    assert rendered[1][1]["google_auth_configured"] is google_on
    assert rendered[1][1]["yandex_auth_configured"] is yandex_on

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.globals["icon"] = lambda name, cls="": ""
    env.globals["url_for"] = lambda name, path="": f"/static/{path}"
    env.globals["static_v"] = lambda path="": f"/static/{path}"

    for tpl_name, extra in (
        ("web/login.html", {"next": "/web/settings"}),
        ("web/register.html", {"form": {}}),
    ):
        html = env.get_template(tpl_name).render(
            csrf="tok",
            error=None,
            flashes=[],
            google_auth_configured=google_on,
            yandex_auth_configured=yandex_on,
            **extra,
        )
        assert ("/web/auth/oauth/google/start" in html) is google_on
        assert ("/web/auth/oauth/yandex/start" in html) is yandex_on
        assert "reset-password" not in html


def test_account_security_template_renders_portrait_upload_and_delete():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.globals["icon"] = lambda name, cls="": ""

    acc_tpl = env.get_template("web/_account_security.html")
    acc_html = acc_tpl.render(
        user=NS(username="alex", email="alex@example.com", avatar_etag="abc123def4567890"),
        csrf="tok-csrf",
        can_change_password=True,
        can_delete_account=False,
        account_delete_blockers=[],
    )
    assert 'action="/web/settings/account/avatar"' in acc_html
    assert 'enctype="multipart/form-data"' in acc_html
    assert "image/svg+xml" in acc_html
    assert 'action="/web/settings/account/avatar/delete"' in acc_html
