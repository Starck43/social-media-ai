"""Isolated unit and route-flow tests for P23-T18:
account portrait upload (raster + sanitized SVG) and Google / Yandex ID OAuth 2.0 sign-in/registration.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import io
import socket
import struct
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.services.account import avatar as avatar_mod

ROOT = Path(__file__).resolve().parents[2]


def _raster(fmt: str, size=(16, 16)) -> bytes:
    data = io.BytesIO()
    Image.new("RGB", size, "#579496").save(data, format=fmt)
    return data.getvalue()


REAL_PNG_1X1 = _raster("PNG", (1, 1))
REAL_JPEG_MIN = _raster("JPEG")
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
        (_raster("GIF"), "image/gif"),
        (_raster("WEBP"), "image/webp"),
        (_raster("AVIF"), "image/avif"),
        (_raster("BMP"), "image/bmp"),
        (_raster("ICO"), "image/x-icon"),
    ],
)
def test_validate_avatar_accepts_supported_raster_formats(payload: bytes, expected_mime: str):
    result = avatar_mod.validate_and_sanitize_avatar(payload)
    assert result.content_type == expected_mime
    assert result.data == payload
    assert len(result.etag) == 16


def test_ico_checks_each_embedded_variant(monkeypatch):
    data = io.BytesIO()
    Image.new("RGBA", (64, 64), "#579496").save(data, "ICO", sizes=[(16, 16), (32, 32), (64, 64)])
    # An ordinary ICO can also have multiple directory entries for the same size.
    second = io.BytesIO()
    Image.new("RGBA", (16, 16), "#834791").save(second, "ICO", sizes=[(16, 16)])
    entries, frames = [], []
    for icon in (data.getvalue(), second.getvalue()):
        for idx in range(struct.unpack_from("<H", icon, 4)[0]):
            meta = struct.unpack_from("<BBBBHHII", icon, 6 + 16 * idx)
            entries.append(meta[:6])
            frames.append(icon[meta[7] : meta[7] + meta[6]])
    start = 6 + 16 * len(frames)
    directory = bytearray(struct.pack("<HHH", 0, 1, len(frames)))
    for meta, frame in zip(entries, frames):
        directory.extend(struct.pack("<BBBBHHII", *meta, len(frame), start))
        start += len(frame)
    payload = bytes(directory) + b"".join(frames)
    real_open = avatar_mod.Image.open
    decoded = []

    def recording_open(*args, **kwargs):
        image = real_open(*args, **kwargs)
        decoded.append(image.size)
        return image

    monkeypatch.setattr(avatar_mod.Image, "open", recording_open)
    result = avatar_mod.validate_and_sanitize_avatar(payload)
    assert result.content_type == "image/x-icon"
    assert result.data == payload
    assert sorted(decoded) == [(16, 16), (16, 16), (32, 32), (64, 64)]
    with pytest.raises(avatar_mod.AvatarValidationError, match="invalid_image"):
        avatar_mod.validate_and_sanitize_avatar(payload[:-16])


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
        (REAL_PNG_1X1[:8], "invalid_image"),
        (REAL_JPEG_MIN[:20], "invalid_image"),
        (_raster("PNG", (2049, 1)), "image_too_large"),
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
    for forbidden in (
        "<script",
        "onload",
        "onclick",
        "foreignobject",
        "iframe",
        "javascript:",
        "evil.example",
        "<style",
        "\\",
    ):
        assert forbidden not in text.lower()
    assert 'href="#safeIcon"' in text
    assert 'fill="#0ea5e9"' in text and 'opacity="0.9"' in text
    assert "style=" not in text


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
    assert png_headers["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert png_headers["Cache-Control"] == "private, no-store"
    assert png_headers["Vary"] == "Cookie"


def test_avatar_route_lifecycle_upload_display_replace_and_reset(monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    from starlette.middleware.sessions import SessionMiddleware

    from app.admin.csrf import CSRFTokenManager, issue_token
    from app.web import settings as web_settings

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-portrait-session")
    manager = CSRFTokenManager("synthetic-only-portrait-tests")
    app.state.csrf_manager = manager
    csrf = manager.generate_token()
    app.include_router(web_settings.router, prefix="/web")
    stored = {"avatar_data": None, "avatar_content_type": None, "avatar_etag": None}
    actor = 42

    async def csrf_route(request):
        return {"csrf": issue_token(request)}

    csrf_route.__annotations__["request"] = Request
    app.get("/test/csrf")(csrf_route)

    @app.middleware("http")
    async def actor_scope(request, call_next):
        request.state.web_user = NS(id=actor, username="alex", is_active=True, **stored) if actor else None
        return await call_next(request)

    class Session:
        @asynccontextmanager
        async def begin(self):
            yield

        async def execute(self, stmt):
            params = stmt.compile().params
            assert actor in params.values()
            for name in stored:
                stored[name] = params[name]

    @asynccontextmanager
    async def session_maker():
        yield Session()

    monkeypatch.setattr("app.core.database.async_session_maker", session_maker)
    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")), autoescape=select_autoescape(["html", "xml"])
    )
    env.globals.update(
        icon=lambda name, cls="": "",
        url_for=lambda name, path="": f"/static/{path}",
        static_v=lambda path="": f"/static/{path}",
    )
    shell_tpl = env.get_template("web/_shell_nav.html")
    base_ctx = dict(
        menu_id="desktop",
        nav=[],
        section="",
        workspaces=[],
        tenant=None,
        csrf=csrf,
        perms=NS(can_open_chat=False, is_platform_admin=False),
    )
    url = "/web/settings/account/avatar"

    def shell():
        return shell_tpl.render(
            user=NS(username="alex", avatar_etag=stored["avatar_etag"], has_admin_access=lambda: False), **base_ctx
        )

    with TestClient(app, base_url="http://localhost") as client:
        csrf = client.get("/test/csrf").json()["csrf"]
        with TestClient(app, base_url="http://localhost") as neighbor:
            foreign_csrf = neighbor.get("/test/csrf").json()["csrf"]
        assert client.get(url).status_code == 404
        assert "AL" in shell() and url not in shell()

        def upload(payload, token=csrf):
            return client.post(
                url,
                data={"_csrf": token},
                files={"avatar": ("portrait", payload, "application/octet-stream")},
                follow_redirects=False,
            )

        def preview(payload, token=csrf, filename="photo.svg"):
            return client.post(
                url + "/preview",
                data={"_csrf": token},
                files={"avatar": (filename, payload, "application/octet-stream")},
                follow_redirects=False,
            )

        # The preview shares the upload guard/validator and must never enter
        # the persistence path, even when replacing an already saved portrait.
        def forbid_session():
            pytest.fail("preview attempted to open a write session")

        with monkeypatch.context() as no_write:
            no_write.setattr("app.core.database.async_session_maker", forbid_session)
            for token in ("wrong", foreign_csrf):
                assert preview(REAL_PNG_1X1, token).status_code == 403
            actor = None
            assert preview(REAL_PNG_1X1).status_code == 403
            actor = 42
            for payload in (b"garbage", REAL_PNG_1X1[:8], b"<svg", b"x" * (avatar_mod.MAX_AVATAR_BYTES + 16385)):
                rejected = preview(payload)
                assert rejected.status_code == 422 and rejected.json()["detail"]
                assert rejected.headers["cache-control"] == "private, no-store"
            for payload, media in ((REAL_PNG_1X1, "image/png"), (REAL_SVG_LOGO, "image/svg+xml")):
                result = preview(payload)
                assert result.status_code == 200 and result.headers["content-type"] == media
                assert result.content == avatar_mod.validate_and_sanitize_avatar(payload).data
                assert result.headers["cache-control"] == "private, no-store"
                assert result.headers["x-content-type-options"] == "nosniff"
                assert "sandbox" in result.headers["content-security-policy"]
            assert stored == {"avatar_data": None, "avatar_content_type": None, "avatar_etag": None}

        assert upload(REAL_PNG_1X1, foreign_csrf).status_code == 403
        assert upload(REAL_PNG_1X1, manager.generate_token()).status_code == 403
        assert upload(REAL_PNG_1X1, "wrong").status_code == 403
        assert stored["avatar_etag"] is None
        assert upload(REAL_PNG_1X1).status_code == 303
        first = stored["avatar_etag"]
        assert stored["avatar_content_type"] == "image/png" and first
        result = client.get(url)
        assert result.content == REAL_PNG_1X1
        assert result.headers["x-content-type-options"] == "nosniff"
        assert result.headers["cache-control"] == "private, no-store"
        assert client.get(url, headers={"if-none-match": result.headers["etag"]}).status_code == 304
        assert f"{url}?v={first}" in shell()

        assert upload(REAL_SVG_LOGO).status_code == 303
        second = stored["avatar_etag"]
        assert second != first and stored["avatar_content_type"] == "image/svg+xml"
        assert client.get(url).headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert f"{url}?v={second}" in shell()
        assert upload(REAL_PNG_1X1[:8]).headers["location"].endswith("#account-avatar-error")
        assert (
            upload(b" " * (avatar_mod.MAX_AVATAR_BYTES + 20_000)).headers["location"].endswith("#account-avatar-error")
        )
        assert stored["avatar_etag"] == second

        actor = None
        assert client.get(url).status_code == 403
        assert upload(REAL_PNG_1X1).status_code == 403
        actor = 42
        assert client.post(url + "/delete", data={"_csrf": foreign_csrf}, follow_redirects=False).status_code == 403
        assert stored["avatar_etag"] == second
        assert client.post(url + "/delete", data={"_csrf": csrf}, follow_redirects=False).status_code == 303
        assert stored["avatar_data"] is None and stored["avatar_etag"] is None
        assert "AL" in shell() and url not in shell()


# ------------------------------------------------------------ social auth ----


def test_social_auth_credential_pair_selection_and_yandex_profile_scope(monkeypatch):
    from app.services.auth import social_login

    assert social_login.SOCIAL_AUTH_SPECS["yandex"].scope == "login:email login:info login:avatar"

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "disk-id")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "disk-secret")

    # A Disk registration does not configure sign-in.
    assert social_login.yandex_auth_configured() is False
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
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "y-auth-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "y-auth-secret")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "y-disk-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "y-disk-secret")

    store = social_login.SocialAuthStateStore()
    resolver = lambda _host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    async def _run():
        # 1. Google with email_verified=False must be rejected
        auth_url = social_login.start_social_auth(
            provider_id="google",
            browser_session_id="sess-1",
            next_target="/web/settings",
            mode="register",
            store=store,
        )
        assert "accounts.google.com" in auth_url
        state_token = auth_url.split("state=")[1].split("&")[0]

        def _google_unverified(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                return httpx.Response(200, json={"access_token": "tok-google"})
            return httpx.Response(
                200, json={"sub": "google-sub-1", "email": "u@gmail.com", "email_verified": False, "name": "Unverified"}
            )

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
            return httpx.Response(
                200,
                json={"sub": "google-sub-2", "email": "User@Gmail.com", "email_verified": True, "given_name": "Alex"},
            )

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
            assert identity.subject == "google-sub-2"
            assert identity.email == "user@gmail.com"
            assert identity.preferred_username == "alex"
            assert pending.next_target == "/web/settings"

        # 3. Yandex ID requests profile scopes and accepts default_email
        y_url = social_login.start_social_auth(
            provider_id="yandex",
            browser_session_id="sess-2",
            mode="register",
            store=store,
        )
        assert "oauth.yandex.ru/authorize" in y_url
        assert "scope=login%3Aemail+login%3Ainfo+login%3Aavatar" in y_url
        y_state = y_url.split("state=")[1].split("&")[0]

        def _yandex_ok(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth.yandex.ru":
                return httpx.Response(200, json={"access_token": "tok-ya"})
            assert request.headers.get("Authorization") == "OAuth tok-ya"
            return httpx.Response(
                200,
                json={"id": "101", "client_id": "y-auth-client", "default_email": "ivan@yandex.ru", "login": "ivan"},
            )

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
            assert identity.subject == "101"
            assert identity.email == "ivan@yandex.ru"
            assert identity.preferred_username == "ivan"
            assert pending.mode == "register"

        # 4. Yandex ID without default_email is rejected (never fabricates login@yandex.ru)
        y_url2 = social_login.start_social_auth(
            provider_id="yandex",
            browser_session_id="sess-2",
            mode="register",
            store=store,
        )
        y_state2 = y_url2.split("state=")[1].split("&")[0]

        def _yandex_no_email(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth.yandex.ru":
                return httpx.Response(200, json={"access_token": "tok-ya-2"})
            return httpx.Response(200, json={"id": "102", "client_id": "y-auth-client", "login": "phone_only_user"})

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
    """Actual HTTP start and callback; only provider and persistence boundaries are doubled."""
    from urllib.parse import parse_qs, urlsplit

    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    from app.admin.csrf import CSRFTokenManager, issue_token
    from app.services.auth import social_login
    from app.web import auth as web_auth

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="synthetic-only-session")
    app.state.csrf_manager = CSRFTokenManager("synthetic-only-oauth-tests")
    app.include_router(web_auth.router, prefix="/web")
    active = NS(id=9, is_active=True, is_superuser=True, display_name="Local name")
    actor = None
    rows = []
    sql = []
    inserted = []
    workspaces = []
    subject = "provider-subject"
    identity = social_login.SocialAuthIdentity("yandex", subject, "alice@example.com", "alice", "Alice")
    store = social_login.social_auth_state_store

    @app.middleware("http")
    async def actor_scope(request, call_next):
        request.state.web_user = actor
        return await call_next(request)

    async def get_session_route(request):
        return {
            "signed_in": request.session.get("token"),
            "recent": bool(web_auth.recent_auth_nonce(request)),
            "csrf": issue_token(request),
        }

    get_session_route.__annotations__["request"] = Request
    app.get("/test/session")(get_session_route)

    class Session:
        async def scalars(self, stmt):
            sql.append(str(stmt))
            return NS(all=lambda: [])

        async def scalar(self, stmt):
            sql.append(str(stmt))
            return rows.pop(0)

        @asynccontextmanager
        async def begin(self):
            yield

        def add(self, binding):
            inserted.append((binding.user_id, binding.provider_id, binding.provider_subject))

        async def flush(self):
            pass

    @asynccontextmanager
    async def session_maker():
        yield Session()

    async def exchange(**kwargs):
        pending = store.consume(
            kwargs["state"], provider_id=kwargs["provider_id"], browser_session_id=kwargs["browser_session_id"]
        )
        return identity, pending

    async def create_user(**kwargs):
        assert kwargs["email"] == identity.email
        return NS(id=55, username=kwargs["username"], is_active=True, display_name=None)

    async def create_workspace(user, name, *, session=None):
        workspaces.append((user.id, name))
        return 301

    monkeypatch.setattr("app.core.database.async_session_maker", session_maker)
    monkeypatch.setattr("app.services.auth.yandex_profile.async_session_maker", session_maker)
    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "synthetic-client")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "synthetic-secret")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "synthetic-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "synthetic-secret")
    monkeypatch.setattr(web_auth, "create_tokens_pair", lambda subject: {"access_token": f"jwt-{subject}"})
    monkeypatch.setattr(web_auth.Role.objects, "get", AsyncMock(return_value=NS(id=2)))
    monkeypatch.setattr(web_auth, "_unique_username", AsyncMock(return_value="alice"))
    monkeypatch.setattr(web_auth.User.objects, "create_user", create_user)
    monkeypatch.setattr(web_auth, "_create_workspace", create_workspace)
    monkeypatch.setattr(web_auth, "remember_workspace", lambda req, resp, uid, tid: resp)
    monkeypatch.setattr(web_auth, "guard_login", AsyncMock())
    monkeypatch.setattr(web_auth, "authenticate", AsyncMock(return_value=active))
    monkeypatch.setattr(web_auth, "clear_login_failures", AsyncMock())
    monkeypatch.setattr(
        web_auth, "render", lambda *args, **kwargs: HTMLResponse("", status_code=kwargs.get("status_code", 200))
    )

    def token(client):
        return client.get("/test/session").json()["csrf"]

    def start(client, mode):
        response = client.post(
            f"/web/auth/oauth/{identity.provider_id}/start",
            data={"_csrf": token(client), "mode": mode, "next": "/web/settings"},
            follow_redirects=False,
        )
        return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]

    def callback(client, state):
        return client.get(
            f"/web/auth/oauth/{identity.provider_id}/callback",
            params={"state": state, "code": "synthetic-code"},
            follow_redirects=False,
        )

    with (
        TestClient(app, base_url="http://localhost") as client,
        TestClient(app, base_url="http://localhost") as neighbor,
    ):
        own_csrf = token(client)
        foreign_csrf = token(neighbor)
        assert own_csrf != foreign_csrf
        for mode in ("login", "register"):
            response = client.post(
                "/web/auth/oauth/google/start", data={"_csrf": foreign_csrf, "mode": mode}, follow_redirects=False
            )
            assert response.headers["location"] == ("/web/login" if mode == "login" else "/web/register")
        password = {"username": "alex", "password": "synthetic", "_csrf": foreign_csrf}
        assert client.post("/web/login", data=password, follow_redirects=False).status_code == 403
        assert (
            client.post(
                "/web/register", data={**password, "email": "a@example.com"}, follow_redirects=False
            ).status_code
            == 403
        )
        assert client.get("/test/session").json()["signed_in"] is None

    with TestClient(app, base_url="http://localhost") as client:
        # Unknown identity, including an unbound local email: no account creation or session.
        rows[:] = [None]
        assert callback(client, start(client, "login")).status_code == 303
        assert client.get("/test/session").json()["signed_in"] is None
        assert "provider_subject" in sql[-1] and "lower(" not in sql[-1]
        assert not inserted and not workspaces

        rows[:] = [None, 42]
        assert callback(client, start(client, "register")).headers["location"] == "/web/login?next=/web/settings"
        assert client.get("/test/session").json()["signed_in"] is None
        assert not inserted and not workspaces

        created = NS(id=55, is_active=True, display_name=None)
        rows[:] = [None, None, created]
        state = start(client, "register")
        assert callback(client, state).status_code == 303
        assert client.get("/test/session").json()["signed_in"] == "jwt-55"
        assert inserted == [(55, "yandex", subject)]
        assert workspaces == [(55, "alice")]
        assert created.display_name == "Alice"
        assert callback(client, state).status_code == 303
        assert len(inserted) == len(workspaces) == 1

    with TestClient(app, base_url="http://localhost") as client:
        # Bound active account signs in only by subject (email can change).
        rows[:] = [active]
        assert callback(client, start(client, "login")).status_code == 303
        assert client.get("/test/session").json()["signed_in"] == "jwt-9"
        assert "provider_subject" in sql[-1] and "is_active" in sql[-1]

    with TestClient(app, base_url="http://localhost") as client:
        rows[:] = [NS(id=7, is_active=False)]
        assert callback(client, start(client, "login")).status_code == 303
        assert client.get("/test/session").json()["signed_in"] is None

    with TestClient(app, base_url="http://localhost") as client:
        # Personal link requires both recent sign-in and explicit CSRF-protected intent.
        identity = social_login.SocialAuthIdentity("google", subject, "alice@example.com", "alice", "Alice")
        actor = active
        rows[:] = [active.id]
        before_login = token(client)
        response = client.post(
            "/web/auth/oauth/google/start", data={"_csrf": before_login, "mode": "link"}, follow_redirects=False
        )
        assert response.status_code == 200 and "location" not in response.headers
        assert not client.get("/test/session").json()["recent"]
        actor = None
        response = client.post(
            "/web/login",
            data={"username": "alex", "password": "synthetic", "_csrf": before_login},
            follow_redirects=False,
        )
        assert response.status_code == 302
        actor = active
        assert token(client) != before_login
        with TestClient(app, base_url="http://localhost") as neighbor:
            foreign = token(neighbor)
        for invalid in (before_login, foreign, app.state.csrf_manager.generate_token()):
            denied = client.post(
                "/web/auth/oauth/google/start", data={"_csrf": invalid, "mode": "link"}, follow_redirects=False
            )
            assert denied.headers["location"].endswith("#account-security")
        assert not any(row[0] == active.id for row in inserted)
        rows[:] = [active, None]
        state = start(client, "link")
        assert callback(client, state).headers["location"].endswith("#account-security")
        assert inserted[-1] == (9, "google", subject)
        assert client.get("/test/session").json()["signed_in"] == "jwt-9"
        assert callback(client, state).status_code == 303
        assert inserted.count((9, "google", subject)) == 1
        rows[:] = [active, NS(user_id=101)]
        assert callback(client, start(client, "link")).status_code == 303
        assert inserted.count((9, "google", subject)) == 1
        # Switching actors between start and callback cannot attach a binding.
        state = start(client, "link")
        actor = NS(id=10, is_active=True)
        assert callback(client, state).status_code == 403
        assert inserted.count((9, "google", subject)) == 1
        actor = active
        state = start(client, "link")
        logged_out = client.post("/web/logout", data={"_csrf": token(client)}, follow_redirects=False)
        assert logged_out.status_code == 302
        actor = None
        assert callback(client, state).status_code == 303
        assert client.get("/test/session").json()["signed_in"] is None
        assert inserted.count((9, "google", subject)) == 1
        # Logout leaves only the owner hint, never a login token or a reusable grant.
        for matching in (False, True):
            rows[:] = [101, active if matching else None]
            start_url = client.get("/web/auth/oauth/google/owner", follow_redirects=False).headers["location"]
            assert urlsplit(start_url).hostname == "accounts.google.com"
            state = parse_qs(urlsplit(start_url).query)["state"][0]
            assert callback(client, state).status_code == 303
            assert client.get("/test/session").json()["signed_in"] == ("jwt-9" if matching else None)
            assert "provider_subject" in sql[-1] and "codename" in sql[-1]
            assert "lower(" not in sql[-1]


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

    from app.admin.csrf import CSRFTokenManager

    req = NS(
        state=NS(web_user=None),
        query_params={},
        session={},
        app=NS(state=NS(csrf_manager=CSRFTokenManager("synthetic"))),
    )
    asyncio.run(web_auth.login_page(req))
    asyncio.run(web_auth.register_page(req))
    assert rendered[0][0] == "web/login.html"
    assert "google_auth_configured" not in rendered[0][1]
    assert rendered[0][1]["yandex_auth_configured"] is yandex_on
    assert rendered[1][0] == "web/register.html"
    assert "google_auth_configured" not in rendered[1][1]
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
        assert "/web/auth/oauth/google" not in html and "accounts.google.com" not in html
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
        account_csrf="bound-account-csrf",
        can_change_password=True,
        can_delete_account=False,
        account_delete_blockers=[],
    )
    assert 'action="/web/settings/account/avatar"' in acc_html
    assert 'enctype="multipart/form-data"' in acc_html
    assert "image/svg+xml" in acc_html
    assert 'action="/web/settings/account/avatar/delete"' in acc_html
    assert acc_html.count('value="bound-account-csrf"') == 2
