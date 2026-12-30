"""Isolated unit tests for P23-T18: account portrait upload (raster + sanitized SVG)
and Google / Yandex ID OAuth 2.0 sign-in/registration.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_module(rel_path: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


avatar_mod = _load_module("app/services/account/avatar.py", "p23_t18_avatar")


# ---------------------------------------------------------------- avatar ----


@pytest.mark.parametrize(
    ("payload", "expected_mime"),
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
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
    raw = (
        b"<!-- Exported from Figma -->\n"
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        b'<defs><linearGradient id="g1"><stop offset="0%" stop-color="#06b6d4"/></linearGradient></defs>'
        b'<circle cx="32" cy="32" r="28" fill="url(#g1)"/>'
        b'<path d="M16 32h32" stroke="#ffffff" stroke-width="4"/>'
        b"</svg>"
    )
    result = avatar_mod.validate_and_sanitize_avatar(raw)
    assert result.content_type == "image/svg+xml"
    text = result.data.decode("utf-8")
    assert 'xmlns="http://www.w3.org/2000/svg"' in text
    assert 'viewBox="0 0 64 64"' in text
    assert "linearGradient" in text
    assert 'fill="url(#g1)"' in text
    assert "Figma" not in text  # XML comments stripped on clean rebuild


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
    assert "<script" not in text.lower()
    assert "onload" not in text.lower()
    assert "onclick" not in text.lower()
    assert "foreignobject" not in text.lower()
    assert "iframe" not in text.lower()
    assert "javascript:" not in text.lower()
    assert "evil.example" not in text.lower()
    assert "<style" not in text.lower()
    assert 'href="#safeIcon"' in text
    assert "fill:#0ea5e9" in text
    assert "\\" not in text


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


# ------------------------------------------------------------ social auth ----


def test_social_auth_state_store_single_use_binding_and_pkce():
    from datetime import datetime, timedelta, timezone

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

    # Wrong browser session or provider fails without leaking state
    with pytest.raises(SocialAuthError):
        store.consume(pending.state_token, provider_id="google", browser_session_id="browser-session-b", now=t0)

    # Fresh token still consumes cleanly for original browser/provider, then replay fails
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
    with pytest.raises(SocialAuthError):
        store.consume(
            pending3.state_token,
            provider_id="google",
            browser_session_id="browser-session-a",
            now=t0 + timedelta(seconds=601),
        )


def test_sanitize_username_base_handles_non_ascii_and_short_inputs():
    from app.services.auth.social_login import sanitize_username_base

    assert sanitize_username_base("Alice.Smith", "alice@example.com") == "alice.smith"
    assert sanitize_username_base("Иван", "ivan.petrov@yandex.ru") == "ivan.petrov"
    generated = sanitize_username_base("!", "a@b.ru")
    assert generated.startswith("user_") and len(generated) >= 8


@pytest.mark.asyncio
async def test_exchange_social_identity_google_and_yandex(monkeypatch):
    import httpx

    from app.services.auth import social_login

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "g-client")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "g-secret")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_ID", "y-disk-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_DISK_CLIENT_SECRET", "y-disk-secret")

    assert social_login.google_auth_configured() is True
    assert social_login.yandex_auth_configured() is True

    store = social_login.SocialAuthStateStore()
    resolver = lambda _host: ["93.184.216.34"]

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

    # 3. Yandex ID with default_email succeeds and uses OAuth header
    y_url = social_login.start_social_auth(
        provider_id="yandex",
        browser_session_id="sess-2",
        mode="register",
        store=store,
    )
    assert "oauth.yandex.ru/authorize" in y_url
    y_state = y_url.split("state=")[1].split("&")[0]

    def _yandex_ok(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.yandex.ru":
            return httpx.Response(200, json={"access_token": "tok-ya"})
        assert request.headers.get("Authorization") == "OAuth tok-ya"
        return httpx.Response(200, json={"default_email": "ivan@yandex.ru", "login": "ivan", "real_name": "Ivan"})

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


# ----------------------------------------- middleware & template contracts ----


def test_middleware_constants_allow_social_oauth_and_avatar_paths():
    tree = ast.parse((ROOT / "app/web/middleware.py").read_text(encoding="utf-8"))
    constants = {}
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


def test_templates_render_avatar_and_social_auth_controls():
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    env = Environment(
        loader=FileSystemLoader(str(ROOT / "app/web/templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.globals["icon"] = lambda name, cls="": ""

    # 1. Sidebar menu: initials fallback vs portrait image
    shell_tpl = env.get_template("web/_shell_nav.html")
    base_ctx = dict(
        menu_id="desktop",
        nav_items=[],
        active_nav="",
        workspaces=[],
        tenant=None,
        csrf="tok-csrf",
        perms=NS(can_open_chat=False, is_platform_admin=False),
    )
    html_initials = shell_tpl.render(user=NS(username="alex", avatar_etag=None), **base_ctx)
    assert "AL" in html_initials
    assert "/web/settings/account/avatar" not in html_initials

    html_portrait = shell_tpl.render(user=NS(username="alex", avatar_etag="abc123def4567890"), **base_ctx)
    assert '/web/settings/account/avatar?v=abc123def4567890' in html_portrait
    assert "shell-avatar--img" in html_portrait

    # 2. Account settings form accepts images + SVG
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

    # 3. Login & register templates hide OAuth buttons when unconfigured and show them when configured
    login_tpl = env.get_template("web/login.html")
    login_off = login_tpl.render(csrf="tok", error=None, flashes=[], next=None)
    assert "/web/auth/oauth/google/start" not in login_off
    assert "reset-password" not in login_off

    login_on = login_tpl.render(
        csrf="tok",
        error=None,
        flashes=[],
        next="/web/settings",
        google_auth_configured=True,
        yandex_auth_configured=True,
    )
    assert "/web/auth/oauth/google/start" in login_on
    assert "/web/auth/oauth/yandex/start" in login_on

    reg_tpl = env.get_template("web/register.html")
    reg_on = reg_tpl.render(
        csrf="tok",
        error=None,
        flashes=[],
        form={},
        google_auth_configured=True,
        yandex_auth_configured=True,
    )
    assert 'action="/web/auth/oauth/google/start"' in reg_on
    assert 'action="/web/auth/oauth/yandex/start"' in reg_on
