"""Registered HTTP routes against PostgreSQL. Only provider I/O is synthetic."""

import io
import secrets
import socket
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from bs4 import BeautifulSoup
from PIL import Image
from sqlalchemy import select, update

from app.core.database import async_session_maker
from app.models import SocialAuthBinding, Tenant, User
from app.models.managers.tenant_manager import TenantUserManager
from app.services.auth import social_login, yandex_profile
from tests.web.test_p23_t18_social_auth_db import _client, _form_csrf
from tests.web.test_web_settings import _cleanup, _register

pytestmark = pytest.mark.tenancy
_ACCOUNT = "/web/settings?tab=account"
_AVATAR = "/web/settings/account/avatar"
_START = "/web/auth/oauth/yandex/start"


def _png(color):
    stream = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(stream, "PNG")
    return stream.getvalue()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "test-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "test-secret")
    username = "t26" + secrets.token_hex(8)
    profile = dict(
        id=str(secrets.randbits(63)),
        client_id="test-client",
        login=username,
        default_email=f"{username}@example.com",
        display_name="Иван Яковлев",
        default_avatar_id="123/private-portrait",
        is_avatar_empty=False,
    )
    external = SimpleNamespace(profile=profile, requests=[], photo=_png("green"), deactivate_user=None)
    original = social_login.exchange_social_identity

    def respond(request):
        if request.url.host == "oauth.yandex.ru":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "test-access"})
        assert request.url.host == "login.yandex.ru" and request.headers["authorization"] == "OAuth test-access"
        return httpx.Response(200, json=profile)

    async def exchange(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await original(
                **kwargs,
                http_client=client,
                resolver=lambda _, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
            )

    async def portrait(_protocol, data, _open, _limit):
        external.requests.append(data)
        if external.deactivate_user is not None:
            async with async_session_maker() as session, session.begin():
                await session.execute(update(User).where(User.id == external.deactivate_user).values(is_active=False))
        return SimpleNamespace(status_code=200, _body=external.photo)

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)
    monkeypatch.setattr(yandex_profile, "_request_once", portrait)
    return external


async def _oauth(client, mode):
    path = _ACCOUNT if mode == "link" else f"/web/{mode}"
    csrf = await _form_csrf(client, path, _START)
    data = {"mode": mode, "_csrf": csrf}
    start = await client.post(_START, data=data, follow_redirects=False)
    assert start.status_code == 303
    query = parse_qs(urlsplit(start.headers["location"]).query)
    assert query["scope"] == ["login:email login:info login:avatar"]
    callback = await client.get(
        "/web/auth/oauth/yandex/callback",
        params={"state": query["state"][0], "code": "test-code"},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    return callback.headers["location"]


async def _binding(subject):
    async with async_session_maker() as session:
        return await session.scalar(
            select(SocialAuthBinding.user_id).where(
                SocialAuthBinding.provider_id == "yandex", SocialAuthBinding.provider_subject == subject
            )
        )


async def _guard_downgrade():
    migration = next(
        rev.module
        for rev in ScriptDirectory.from_config(Config("alembic.ini")).walk_revisions()
        if rev.path.endswith("p23t26_yandex_profile.py")
    )

    def rehearse(conn):
        with Operations.context(MigrationContext.configure(conn)):
            with pytest.raises(RuntimeError, match="Cannot remove account names"):
                migration.downgrade()

    async with async_session_maker() as session:
        connection = await session.connection()
        await connection.run_sync(rehearse)
        await session.rollback()


async def test_register_account_and_keep_local_portrait_reset(provider):
    email = provider.profile["default_email"]
    subject = provider.profile["id"]
    try:
        async with await _client() as client:
            assert "При регистрации сохраним почту, имя и аватар" not in (await client.get("/web/register")).text
            await _oauth(client, "register")
            user = await User.objects.get(email=email)
            assert user.username == provider.profile["login"] and user.display_name == "Иван Яковлев"
            assert await _binding(subject) == user.id
            (membership,) = await TenantUserManager().web_memberships(user.id)
            async with async_session_maker() as session:
                assert (await session.get(Tenant, membership.tenant_id)).name == user.username
            profile = await client.get(_ACCOUNT)
            html = BeautifulSoup(profile.text, "html.parser")
            assert "Иван Яковлев" in html.select_one(".shell-account-trigger").text
            assert user.username in html.select_one('[aria-labelledby="account-profile"]').text
            assert all(
                private not in profile.text
                for private in ("private-portrait", "avatars.yandex.net", "test-access", "test-secret")
            )
            assert len(provider.requests) == 1 and b"/123/private-portrait/islands-200 " in provider.requests[0]
            portrait = await client.get(_AVATAR)
            assert portrait.content == user.avatar_data and portrait.headers["cache-control"] == "private, no-store"
            await _guard_downgrade()
            csrf = await _form_csrf(client, _ACCOUNT, _AVATAR)
            await client.post(_AVATAR + "/delete", data={"_csrf": csrf}, follow_redirects=False)
            assert (await client.get(_AVATAR)).status_code == 404
        provider.profile.update(default_email="different@example.com", display_name="Новое имя")
        async with await _client() as fresh:
            await _oauth(fresh, "login")
            assert (await fresh.get(_ACCOUNT, follow_redirects=False)).status_code == 200
            current = await User.objects.get(id=user.id)
            assert current.email == email and current.display_name == user.display_name
            assert current.avatar_data is None and current.avatar_import_blocked
            assert len(provider.requests) == 1
    finally:
        await _cleanup(await User.objects.get(email=email))
        assert await _binding(subject) is None


@pytest.mark.parametrize("uploaded", [True, False])
async def test_password_account_needs_explicit_link_and_keeps_local_data(provider, uploaded):
    subject = provider.profile["id"]
    owner = None
    try:
        async with await _client() as client, await _client() as anonymous:
            owner, _ = await _register(client, "T26Owner")
            provider.profile["default_email"] = owner.email.lower()
            for mode in ("login", "register"):
                target = await _oauth(anonymous, mode)
                assert target == "/web/login?next=/web/settings"
                assert "подключите Яндекс ID" in (await anonymous.get(target)).text
                assert (await anonymous.get(_ACCOUNT, follow_redirects=False)).status_code != 200
                assert not provider.requests and await _binding(subject) is None
            if uploaded:
                csrf = await _form_csrf(client, _ACCOUNT, _AVATAR)
                await client.post(
                    _AVATAR, data={"_csrf": csrf}, files={"avatar": ("account.png", _png("red"), "image/png")}
                )
            assert (await _oauth(client, "link")).endswith("#account-security")
            assert await _binding(subject) == owner.id
            linked = await User.objects.get(id=owner.id)
            assert linked.display_name == "Иван Яковлев"
            assert len(provider.requests) == (0 if uploaded else 1)
        async with await _client() as fresh:
            await _oauth(fresh, "login")
            current = await User.objects.get(id=owner.id)
            assert (
                current.display_name == "Иван Яковлев"
                and current.username == owner.username
                and current.email == owner.email
            )
            assert (await fresh.get(_AVATAR)).content == current.avatar_data
            assert len(provider.requests) == (0 if uploaded else 1)
            if uploaded:
                assert current.avatar_data == _png("red")
    finally:
        await _cleanup(owner)
        assert await _binding(subject) is None


async def test_optional_fields_can_fail_without_blocking_registration_or_login(provider):
    email = provider.profile["default_email"]
    provider.profile.pop("display_name")
    provider.photo = b"invalid raster"
    try:
        async with await _client() as client:
            await _oauth(client, "register")
            assert (await client.get(_ACCOUNT, follow_redirects=False)).status_code == 200
            user = await User.objects.get(email=email)
            assert user.display_name is None and user.avatar_data is None
            assert len(provider.requests) == 1
        provider.profile.update(display_name="Новое имя")
        async with await _client() as fresh:
            await _oauth(fresh, "login")
            assert (await fresh.get(_ACCOUNT, follow_redirects=False)).status_code == 200
            current = await User.objects.get(id=user.id)
            assert current.display_name == "Новое имя" and current.avatar_data is None and len(provider.requests) == 2
    finally:
        await _cleanup(await User.objects.get(email=email))
        assert await _binding(provider.profile["id"]) is None


async def test_deactivation_during_portrait_fetch_prevents_new_session(provider):
    owner = None
    try:
        async with await _client() as client:
            owner, _ = await _register(client, "T26Race")
            provider.profile.pop("display_name")
            provider.profile["is_avatar_empty"] = True
            await _oauth(client, "link")
        provider.profile.update(display_name="Иван", is_avatar_empty=False)
        provider.deactivate_user = owner.id
        async with await _client() as fresh:
            assert await _oauth(fresh, "login") == "/web/login"
            current = await User.objects.get(id=owner.id)
            assert not current.is_active and current.display_name is None and current.avatar_data is None
            async with async_session_maker() as session, session.begin():
                await session.execute(update(User).where(User.id == owner.id).values(is_active=True))
            assert (await fresh.get(_ACCOUNT, follow_redirects=False)).status_code != 200
    finally:
        await _cleanup(owner)
        assert await _binding(provider.profile["id"]) is None
