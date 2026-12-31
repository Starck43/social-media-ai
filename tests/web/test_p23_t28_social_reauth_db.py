"""HTTP + PostgreSQL reauthentication, one actor and one requested provider per flow."""

import secrets
import socket
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import delete, select

from app.core.database import async_session_maker
from app.main import create_application
from app.models import SocialAuthBinding, User
from app.models.identity.login_attempt import LoginAttempt
from app.services.auth import social_login, yandex_profile
from app.web import auth
from tests.shared.social_owner import platform_owner
from tests.web.test_p23_t18_social_auth_db import _client, _form_csrf
from tests.web.test_p23_t26_yandex_profile_db import _png
from tests.web.test_web_settings import PASSWORD, _cleanup, _csrf, _register

pytestmark = pytest.mark.tenancy
_ACCOUNT = "/web/settings?tab=account"
_SECURITY = _ACCOUNT + "#account-security"
_GOOGLE = "/web/auth/oauth/google"
_YANDEX = "/web/auth/oauth/yandex"


@pytest.fixture
def external(monkeypatch):
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    for provider in ("GOOGLE", "YANDEX"):
        monkeypatch.setattr(social_login.settings, f"{provider}_AUTH_CLIENT_ID", "synthetic-id")
        monkeypatch.setattr(social_login.settings, f"{provider}_AUTH_CLIENT_SECRET", "synthetic-secret")
    key = "t28" + secrets.token_hex(8)
    profiles = SimpleNamespace(
        google=dict(
            sub=key,
            email=f"{key}@example.com",
            email_verified=True,
            given_name=key,
            name="Лев Яковлев",
            picture="https://lh3.googleusercontent.com/a-/opaque_photo=s96-c",
        ),
        yandex=dict(
            id=str(secrets.randbits(63)),
            client_id="synthetic-id",
            display_name="Другое имя",
            default_avatar_id="123/private-portrait",
            is_avatar_empty=False,
        ),
        portraits=[],
    )
    original = social_login.exchange_social_identity

    def respond(request):
        if request.url.host in ("oauth2.googleapis.com", "oauth.yandex.ru"):
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if request.url.host == "openidconnect.googleapis.com":
            assert request.headers["authorization"] == "Bearer synthetic-access"
            return httpx.Response(200, json=profiles.google)
        assert request.url.host == "login.yandex.ru" and request.headers["authorization"] == "OAuth synthetic-access"
        return httpx.Response(200, json=profiles.yandex)

    async def exchange(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await original(
                **kwargs,
                http_client=client,
                resolver=lambda _, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
            )

    async def portrait(_protocol, data, _opener, _limit):
        profiles.portraits.append(data)
        return SimpleNamespace(status_code=200, _body=_png("green"))

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)
    monkeypatch.setattr(yandex_profile, "_request_once", portrait)
    return profiles


async def _start(client, base, mode):
    path = _ACCOUNT if mode == "link" else "/web/" + mode
    csrf = await _form_csrf(client, path, base + "/start")
    return await client.post(base + "/start", data={"_csrf": csrf, "mode": mode}, follow_redirects=False)


async def _complete(client, base, response):
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    assert url.hostname == ("accounts.google.com" if base == _GOOGLE else "oauth.yandex.ru")
    return await client.get(
        base + "/callback",
        params={"code": "synthetic-code", "state": parse_qs(url.query)["state"][0]},
        follow_redirects=False,
    )


def _challenge(response, base, method):
    assert response.headers["cache-control"] == "private, no-store"
    html = BeautifulSoup(response.text, "html.parser")
    form = html.find("input", attrs={"name": "method", "value": method}).find_parent("form")
    assert form["method"] == "post" and form["action"] == base + "/reauth"
    return {field["name"]: field.get("value", "") for field in form.find_all("input")}


async def _providers(user_id):
    async with async_session_maker() as session:
        return set(
            await session.scalars(select(SocialAuthBinding.provider_id).where(SocialAuthBinding.user_id == user_id))
        )


@pytest.mark.parametrize("email_style", [False, True], ids=["username", "email-style"])
async def test_stale_password_link_enforces_csrf_credentials_and_replay(external, monkeypatch, email_style):
    # A unique test address keeps the shared throttle independent and removable.
    address = "2001:db8::" + secrets.token_hex(2) + ":" + secrets.token_hex(2)
    transport = httpx.ASGITransport(app=create_application(), client=(address, 1234))
    owner = None
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="https://testserver", follow_redirects=True
        ) as client:
            if email_style:
                suffix = secrets.token_hex(6)
                username = f"display-{suffix}@example.com"
                email = f"owner-{suffix}@example.com"
                registered = await client.post(
                    "/web/register",
                    data={
                        "_csrf": await _csrf(client, "/web/register"),
                        "username": username,
                        "email": email,
                        "password": PASSWORD,
                    },
                    follow_redirects=False,
                )
                owner = await User.objects.get(email=email)
                assert registered.status_code == 302 and owner.username == username
            else:
                owner, _ = await _register(client, "T28Owner")
            assert _GOOGLE not in (await client.get(_ACCOUNT)).text
            account_token = await _form_csrf(client, _ACCOUNT, "/web/settings/account/avatar")
            denied = await client.post(
                _GOOGLE + "/start", data={"_csrf": account_token, "mode": "link"}, follow_redirects=False
            )
            assert denied.status_code == 403 and not await _providers(owner.id)
            async with platform_owner(owner):
                monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: time.time() + 601))
                page = await client.get(_ACCOUNT)
                assert "Войдите заново для подключения" not in page.text and "import_profile" not in page.text
                prompt = await _start(client, _GOOGLE, "link")
                assert prompt.status_code == 200 and owner.username in prompt.text
                data = _challenge(prompt, _GOOGLE, "password")
                denied = await client.post(
                    _GOOGLE + "/reauth", data={**data, "password": PASSWORD, "_csrf": "foreign"}, follow_redirects=False
                )
                assert denied.headers["location"] == _SECURITY and not await _providers(owner.id)
                denied = await client.post(
                    _GOOGLE + "/reauth", data={**data, "password": "invalid-password"}, follow_redirects=False
                )
                assert denied.status_code == 400 and not await _providers(owner.id)
                retry = _challenge(denied, _GOOGLE, "password")
                assert retry["challenge"] != data["challenge"]
                replay = await client.post(
                    _GOOGLE + "/reauth", data={**data, "password": PASSWORD}, follow_redirects=False
                )
                assert replay.headers["location"] == _SECURITY
                valid = {**retry, "password": PASSWORD}
                redirect = await client.post(_GOOGLE + "/reauth", data=valid, follow_redirects=False)
                assert redirect.status_code == 303 and not await _providers(owner.id)
                replay = await client.post(_GOOGLE + "/reauth", data=valid, follow_redirects=False)
                assert replay.headers["location"] == _SECURITY
                linked = await _complete(client, _GOOGLE, redirect)
                assert linked.headers["location"] == _SECURITY and await _providers(owner.id) == {"google"}
                current = await User.objects.get(id=owner.id)
                assert current.display_name == "Лев Яковлев" and current.email == owner.email
                assert current.avatar_data and len(external.portraits) == 1
                assert b"GET /a-/opaque_photo=s96-c " in external.portraits[0]
                assert "opaque_photo" not in (await client.get(_ACCOUNT)).text
    finally:
        if owner:
            async with async_session_maker() as session, session.begin():
                await session.execute(
                    delete(LoginAttempt).where(LoginAttempt.identifier.in_([address, owner.username.casefold()]))
                )
            await _cleanup(owner)
            assert not await _providers(owner.id)


async def test_bound_provider_reauth_checks_subject_before_resuming_target(external, monkeypatch):
    owner = None
    try:
        async with await _client() as client:
            owner, _ = await _register(client, "T28Subject")
            async with platform_owner(owner):
                await _complete(client, _GOOGLE, await _start(client, _GOOGLE, "link"))
                owner = await User.objects.get(id=owner.id)
                assert owner.display_name == "Лев Яковлев" and owner.avatar_data and len(external.portraits) == 1
                monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: time.time() + 601))
                subject = external.google["sub"]
                for verified in (False, True):
                    prompt = await _start(client, _YANDEX, "link")
                    assert prompt.status_code == 200 and "Подключение Яндекс ID" in prompt.text
                    data = _challenge(prompt, _YANDEX, "google")
                    redirect = await client.post(_YANDEX + "/reauth", data=data, follow_redirects=False)
                    # The wrong subject has the exact same verified email.
                    external.google["sub"] = subject if verified else subject + "-other"
                    resumed = await _complete(client, _GOOGLE, redirect)
                    assert await _providers(owner.id) == {"google"}
                    if not verified:
                        assert resumed.headers["location"] == _SECURITY
                        continue
                    linked = await _complete(client, _YANDEX, resumed)
                    assert linked.headers["location"] == _SECURITY and await _providers(owner.id) == {
                        "google",
                        "yandex",
                    }
                    assert len(external.portraits) == 1
                    current = await User.objects.get(id=owner.id)
                    assert current.display_name == owner.display_name and current.avatar_data == owner.avatar_data
                logged_out = await client.post(
                    "/web/logout", data={"_csrf": await _csrf(client, _ACCOUNT)}, follow_redirects=False
                )
                assert logged_out.status_code == 302
                returned = await client.get(_GOOGLE + "/owner", follow_redirects=False)
                await _complete(client, _GOOGLE, returned)
                assert (await client.get(_ACCOUNT, follow_redirects=False)).status_code == 200
                assert len(external.portraits) == 1
                await client.post("/web/logout", data={"_csrf": await _csrf(client, _ACCOUNT)}, follow_redirects=False)
                pending = await client.get(_GOOGLE + "/owner", follow_redirects=False)
            # Role revoked between authorization and the provider response.
            await _complete(client, _GOOGLE, pending)
            assert (await client.get(_ACCOUNT, follow_redirects=False)).status_code != 200
            assert (await client.get(_GOOGLE + "/owner", follow_redirects=False)).status_code == 404
    finally:
        await _cleanup(owner)
