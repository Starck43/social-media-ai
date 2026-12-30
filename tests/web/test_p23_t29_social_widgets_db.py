"""Widget routes, real account binding and local sessions, no live provider calls."""

import secrets
import socket
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import SocialAuthBinding, User
from app.services.auth import social_login
from app.web import auth
from tests.shared.google_widget import google_widget  # noqa: F401
from tests.web.test_p23_t18_social_auth_db import _client, _form_csrf
from tests.web.test_web_settings import _cleanup, _register

pytestmark = pytest.mark.tenancy
GOOGLE = "/web/auth/oauth/google"
YANDEX = "/web/auth/oauth/yandex"
ACCOUNT = "/web/settings?tab=account"
SECURITY = ACCOUNT + "#account-security"


@pytest.fixture
def yandex(monkeypatch):
    original = social_login.exchange_social_identity
    profile = dict(
        id=str(secrets.randbits(63)),
        client_id="yandex-test-client",
        display_name="Лев",
        default_email=f"u{secrets.token_hex(6)}@example.com",
    )

    def respond(request):
        if request.url.host == "oauth.yandex.ru":
            assert request.method == "POST" and parse_qs(request.content.decode())["code_verifier"]
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        assert request.url.host == "login.yandex.ru" and request.headers["authorization"] == "OAuth synthetic-access"
        return httpx.Response(200, json=profile)

    async def exchange(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await original(
                **kwargs,
                http_client=client,
                resolver=lambda _, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
            )

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)
    return profile


async def configure(client, base, mode, **fields):
    if "_csrf" not in fields:
        fields["_csrf"] = await _form_csrf(client, ACCOUNT if mode == "link" else "/web/" + mode, base + "/start")
    response = await client.post(base + "/widget", data={"mode": mode, **fields}, follow_redirects=False)
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    return response.json(), fields["_csrf"]


async def post_google(client, google_widget, config, csrf, **extra):
    claims = {"sub": google_widget.subject, "email": google_widget.email, **extra}
    credential = google_widget.sign(config["nonce"], **claims)
    response = await client.post(
        GOOGLE + "/credential",
        data={"_csrf": csrf, "state": config["state"], "credential": credential},
        follow_redirects=False,
    )
    assert response.status_code == 303 and credential not in response.headers["location"]
    return response.headers["location"]


async def callback(client, config, **params):
    response = await client.get(
        YANDEX + "/callback", params={"state": config["state"], **params}, follow_redirects=False
    )
    assert response.status_code == 303 and response.headers["location"] == YANDEX + "/complete"
    done = await client.get(response.headers["location"], follow_redirects=False)
    assert done.status_code == 200 and done.headers["referrer-policy"] == "no-referrer"
    html = BeautifulSoup(done.text, "html.parser")
    assert html.body["data-state"] == config["state"]
    assert all(s not in done.text for s in ("synthetic-code", "synthetic-access", "accounts.google.com"))
    assert (await client.get(YANDEX + "/complete", follow_redirects=False)).status_code == 303
    return html.find("a")["href"]


async def bindings(uid):
    async with async_session_maker() as session:
        return dict(
            (
                await session.execute(
                    select(SocialAuthBinding.provider_id, SocialAuthBinding.provider_subject).where(
                        SocialAuthBinding.user_id == uid
                    )
                )
            ).all()
        )


async def test_google_widget_registration_login_and_csrf(google_widget):
    try:
        async with await _client() as client:
            blocked = await client.post(GOOGLE + "/widget", data={"mode": "register", "_csrf": "invalid"})
            assert blocked.status_code == 403
            config, csrf = await configure(client, GOOGLE, "register", next="https://outside.example/")
            assert await post_google(client, google_widget, config, "foreign") == "/web/login"
            assert await User.objects.get(email=google_widget.email) is None
            assert await post_google(client, google_widget, config, csrf) == "/web/"
            owner = await User.objects.get(email=google_widget.email)
            assert owner.display_name == "Лев Яковлев" and await bindings(owner.id) == {"google": google_widget.subject}
        async with await _client() as fresh:
            config, csrf = await configure(fresh, GOOGLE, "login", next="/web/settings")
            assert await post_google(fresh, google_widget, config, csrf, email="another@example.com") == "/web/settings"
            assert (await fresh.get(ACCOUNT, follow_redirects=False)).status_code == 200
            assert (await User.objects.get(id=owner.id)).email == google_widget.email
    finally:
        await _cleanup(await User.objects.get(email=google_widget.email))


async def test_google_link_only_after_local_auth_and_bound_reauth(google_widget, yandex, monkeypatch):
    owner = None
    try:
        async with await _client() as client, await _client() as stranger:
            owner, _ = await _register(client, "T29Owner")
            config, csrf = await configure(stranger, GOOGLE, "login")
            assert await post_google(stranger, google_widget, config, csrf, email=owner.email) == "/web/login"
            assert not await bindings(owner.id)
            config, csrf = await configure(client, GOOGLE, "link")
            assert await post_google(client, google_widget, config, csrf) == SECURITY
            assert await bindings(owner.id) == {"google": google_widget.subject}
            monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: time.time() + 601))
            denied = await client.post(YANDEX + "/widget", data={"_csrf": csrf, "mode": "link"})
            assert denied.status_code == 409 and denied.json()["error"] == "reauth_required"
            prompt = await client.post(YANDEX + "/start", data={"_csrf": csrf, "mode": "link"})
            challenge = BeautifulSoup(prompt.text, "html.parser").find("input", attrs={"name": "challenge"})["value"]
            config, _ = await configure(client, GOOGLE, "reauth", _csrf=csrf, challenge=challenge)
            assert await post_google(client, google_widget, config, csrf, sub="unknown") == SECURITY
            assert await bindings(owner.id) == {"google": google_widget.subject}
            config, _ = await configure(client, GOOGLE, "reauth", _csrf=csrf, challenge=challenge)
            target = await post_google(client, google_widget, config, csrf)
            assert urlsplit(target).hostname == "oauth.yandex.ru"
            result = await client.get(
                YANDEX + "/callback",
                params={"state": parse_qs(urlsplit(target).query)["state"][0], "code": "synthetic-code"},
                follow_redirects=False,
            )
            assert result.headers["location"] == SECURITY
            assert await bindings(owner.id) == {"google": google_widget.subject, "yandex": yandex["id"]}
    finally:
        await _cleanup(owner)


async def test_yandex_widget_clean_popup_and_single_use_reauth_resume(google_widget, yandex, monkeypatch):
    try:
        async with await _client() as client:
            config, _ = await configure(client, YANDEX, "register")
            assert await callback(client, config, code="synthetic-code") == "/web/"
            owner = await User.objects.get(email=yandex["default_email"])
            assert await bindings(owner.id) == {"yandex": yandex["id"]}
            monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: time.time() + 601))
            csrf = await _form_csrf(client, ACCOUNT, GOOGLE + "/start")
            prompt = await client.post(GOOGLE + "/start", data={"_csrf": csrf, "mode": "link"})
            challenge = BeautifulSoup(prompt.text, "html.parser").find("input", attrs={"name": "challenge"})["value"]
            config, _ = await configure(client, YANDEX, "reauth", _csrf=csrf, challenge=challenge)
            assert await callback(client, config, code="synthetic-code") == YANDEX + "/continue"
            next_step = await client.get(YANDEX + "/continue", follow_redirects=False)
            assert urlsplit(next_step.headers["location"]).hostname == "accounts.google.com"
            again = await client.get(YANDEX + "/continue", follow_redirects=False)
            assert again.headers["location"] == SECURITY and await bindings(owner.id) == {"yandex": yandex["id"]}
        async with await _client() as fresh:
            config, _ = await configure(fresh, YANDEX, "login")
            assert await callback(fresh, config, error="access_denied") == "/web/login"
            assert (await fresh.get(ACCOUNT, follow_redirects=False)).status_code != 200
    finally:
        await _cleanup(await User.objects.get(email=yandex["default_email"]))
