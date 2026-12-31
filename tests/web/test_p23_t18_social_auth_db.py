"""P23-T18 acceptance with real PostgreSQL and synthetic OAuth responses only."""

from __future__ import annotations

import asyncio
import io
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select, update

from app.core.database import async_session_maker
from app.main import create_application
from app.models import SocialAuthBinding, Tenant, User
from app.models.managers.tenant_manager import TenantUserManager
from app.services.auth import social_login
from tests.web.test_web_settings import _cleanup, _csrf, _register

pytestmark = pytest.mark.tenancy


async def _client() -> AsyncClient:
    # Production-like test settings emit Secure session cookies. HTTPS in the
    # in-process transport preserves them without weakening cookie policy.
    return AsyncClient(
        transport=ASGITransport(app=create_application()), base_url="https://testserver", follow_redirects=True
    )


async def _form_csrf(client, path, action):
    response = await client.get(path)
    assert response.status_code == 200
    form = BeautifulSoup(response.text, "html.parser").find("form", action=action)
    assert form is not None
    token = form.find("input", attrs={"name": "_csrf"})
    assert token and token.get("value")
    return token["value"]


async def test_p23_t18_identity_and_portrait_persistence(monkeypatch):
    """Real user/workspace/identity constraints, HTTP cookie and avatar ownership."""
    nonce = secrets.token_hex(8)
    subject = f"t18-{nonce}"
    new_subject = f"t18-new-{nonce}"
    new_username = f"t18new{nonce}"
    new_email = f"{new_username}@example.com"
    owner = other = new_user = None
    identity = None

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "synthetic-signin-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "synthetic-signin-secret")

    async def exchange(**kwargs):
        pending = social_login.social_auth_state_store.consume(
            kwargs["state"], provider_id=kwargs["provider_id"], browser_session_id=kwargs["browser_session_id"]
        )
        return identity, pending

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)

    async def oauth(client, mode, *, already_linked=False):
        path = (
            "/web/settings?tab=account" if mode == "link" else "/web/register" if mode == "register" else "/web/login"
        )
        csrf = await _form_csrf(
            client, path, "/web/settings/account/avatar" if already_linked else "/web/auth/oauth/yandex/start"
        )
        start = await client.post(
            "/web/auth/oauth/yandex/start", data={"_csrf": csrf, "mode": mode}, follow_redirects=False
        )
        assert start.status_code == 303
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        callback = await client.get(
            "/web/auth/oauth/yandex/callback", params={"state": state, "code": "synthetic-code"}, follow_redirects=False
        )
        assert callback.status_code == 303
        return callback

    async def bindings():
        async with async_session_maker() as session:
            return list(
                (
                    await session.scalars(
                        select(SocialAuthBinding).where(SocialAuthBinding.provider_subject.in_((subject, new_subject)))
                    )
                ).all()
            )

    async def signed_in(client):
        return (await client.get("/web/settings?tab=account", follow_redirects=False)).status_code == 200

    try:
        async with await _client() as first, await _client() as second, await _client() as third:
            owner, _ = await _register(first, "T18Owner")
            other, _ = await _register(second, "T18Other")
            identity = social_login.SocialAuthIdentity("yandex", subject, owner.email.lower(), "t18", "T18")

            # The local email cannot authenticate this new external identity.
            assert (await oauth(third, "login")).headers["location"] == "/web/login?next=/web/settings"
            assert (await oauth(third, "register")).headers["location"] == "/web/login?next=/web/settings"
            assert not await signed_in(third) and not await bindings()

            # Owner authenticated by password; explicit link is stored exactly once.
            assert 'action="/web/auth/oauth/yandex/start"' in (await first.get("/web/settings?tab=account")).text
            assert (await oauth(first, "link")).headers["location"].endswith("#account-security")
            # The linked UI hides its start form. Repeat with the current bound
            # account token from the avatar form, never a generic page token.
            assert 'action="/web/auth/oauth/yandex/start"' not in (await first.get("/web/settings?tab=account")).text
            assert (await oauth(first, "link", already_linked=True)).headers["location"].endswith("#account-security")
            assert [(row.user_id, row.provider_subject) for row in await bindings()] == [(owner.id, subject)]
            assert 'action="/web/auth/oauth/yandex/start"' not in (await first.get("/web/settings?tab=account")).text
            assert 'action="/web/auth/oauth/yandex/start"' in (await second.get("/web/settings?tab=account")).text
            await oauth(second, "link")
            assert [(row.user_id, row.provider_subject) for row in await bindings()] == [(owner.id, subject)]

            # Valid image is private to the caller; reset restores initials.
            payload = io.BytesIO()
            Image.new("RGB", (16, 16), "#579496").save(payload, "PNG")
            portrait_url = "/web/settings/account/avatar"
            csrf = await _form_csrf(first, "/web/settings?tab=account", portrait_url)
            uploaded = await first.post(
                portrait_url,
                data={"_csrf": csrf},
                files={"avatar": ("portrait.png", payload.getvalue(), "image/png")},
                follow_redirects=False,
            )
            assert uploaded.status_code == 303
            portrait = await first.get(portrait_url)
            assert portrait.content == payload.getvalue() and portrait.headers["cache-control"] == "private, no-store"
            assert (await second.get(portrait_url)).status_code == 404
            await first.post(portrait_url + "/delete", data={"_csrf": csrf}, follow_redirects=False)
            assert (await first.get(portrait_url)).status_code == 404

            # Bound subject continues working if provider contact metadata changes.
            identity = social_login.SocialAuthIdentity("yandex", subject, other.email.lower(), "t18", "T18")
            await oauth(third, "login")
            account = await third.get("/web/settings?tab=account")
            assert owner.username in account.text and await signed_in(third)
            assert (await User.objects.get(id=owner.id)).email == owner.email

            # Existing binding must survive a refused downgrade.
            async with async_session_maker() as session, session.begin():
                connection = await session.connection()
                migration = next(
                    rev.module
                    for rev in ScriptDirectory.from_config(Config("alembic.ini")).walk_revisions()
                    if rev.path.endswith("p23t18_social_identity.py")
                )

                def rehearse(conn):
                    with Operations.context(MigrationContext.configure(conn)):
                        with pytest.raises(RuntimeError, match="Cannot remove populated sign-in bindings"):
                            migration.downgrade()

                await connection.run_sync(rehearse)
            assert [(row.user_id, row.provider_subject) for row in await bindings()] == [(owner.id, subject)]

            # Inactive users do not receive a fresh session.
            async with async_session_maker() as session, session.begin():
                await session.execute(update(User).where(User.id == owner.id).values(is_active=False))
            async with await _client() as inactive:
                await oauth(inactive, "login")
                assert not await signed_in(inactive)
            async with async_session_maker() as session, session.begin():
                await session.execute(update(User).where(User.id == owner.id).values(is_active=True))

            # Registration creates one account, one workspace, one binding.
            identity = social_login.SocialAuthIdentity("yandex", new_subject, new_email, new_username, "T18 new")
            async with await _client() as sign_up:
                await oauth(sign_up, "register")
                new_user = await User.objects.get(email=new_email)
                assert new_user is not None and await signed_in(sign_up)
                assert len(await TenantUserManager().web_memberships(new_user.id)) == 1
            async with await _client() as repeat:
                assert (await oauth(repeat, "register")).headers["location"] == "/web/login?next=/web/settings"
                assert not await signed_in(repeat)
            assert sorted((row.user_id, row.provider_subject) for row in await bindings()) == sorted(
                [(owner.id, subject), (new_user.id, new_subject)]
            )
    finally:
        # Include the registration row if the route committed before an assertion failed.
        new_user = new_user or await User.objects.get(email=new_email)
        await _cleanup(new_user, other, owner)
        assert not await bindings()
        async with async_session_maker() as session:
            assert await session.scalar(select(func.count()).select_from(User).where(User.email == new_email)) == 0


@pytest.mark.parametrize("winner", ["password", "oauth"])
async def test_p23_t18_concurrent_case_variant_registration_is_atomic(monkeypatch, winner):
    """Both requests pass their initial checks, then the DB decides the sole winner."""
    nonce = secrets.token_hex(8)
    address = f"t18race{nonce}@example.com"
    password_email = f"T18Race{nonce}@example.com"
    password_username = f"pw{nonce}"
    oauth_username = f"oa{nonce}"
    subject = f"t18race-{nonce}"
    password_workspace = f"Password race {nonce}"
    oauth_workspace = oauth_username
    identity = social_login.SocialAuthIdentity("yandex", subject, address, oauth_username, oauth_workspace)
    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "https://testserver")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_ID", "synthetic-signin-client")
    monkeypatch.setattr(social_login.settings, "YANDEX_AUTH_CLIENT_SECRET", "synthetic-signin-secret")

    async def exchange(**kwargs):
        pending = social_login.social_auth_state_store.consume(
            kwargs["state"], provider_id=kwargs["provider_id"], browser_session_id=kwargs["browser_session_id"]
        )
        return identity, pending

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)
    original_create = User.objects.create_user
    ready = {mode: asyncio.Event() for mode in ("password", "oauth")}
    release = {mode: asyncio.Event() for mode in ready}

    async def coordinated_create(*args, **kwargs):
        mode = "password" if kwargs["username"] == password_username else "oauth"
        ready[mode].set()
        await asyncio.wait_for(release[mode].wait(), timeout=20)
        return await original_create(*args, **kwargs)

    monkeypatch.setattr(User.objects, "create_user", coordinated_create)
    pending_tasks = {}
    try:
        async with await _client() as password_client, await _client() as oauth_client:
            password_csrf = await _csrf(password_client, "/web/register")
            oauth_csrf = await _form_csrf(oauth_client, "/web/register", "/web/auth/oauth/yandex/start")
            start = await oauth_client.post(
                "/web/auth/oauth/yandex/start", data={"_csrf": oauth_csrf, "mode": "register"}, follow_redirects=False
            )
            state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
            pending_tasks["password"] = asyncio.create_task(
                password_client.post(
                    "/web/register",
                    data={
                        "_csrf": password_csrf,
                        "username": password_username,
                        "email": password_email,
                        "password": "Synthetic-only-password-1",
                        "workspace": password_workspace,
                    },
                    follow_redirects=False,
                )
            )
            pending_tasks["oauth"] = asyncio.create_task(
                oauth_client.get(
                    "/web/auth/oauth/yandex/callback",
                    params={"state": state, "code": "synthetic-code"},
                    follow_redirects=False,
                )
            )
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready.values())), timeout=20)
            release[winner].set()
            won = await asyncio.wait_for(pending_tasks[winner], timeout=20)
            release["password" if winner == "oauth" else "oauth"].set()
            lost = await asyncio.wait_for(pending_tasks["password" if winner == "oauth" else "oauth"], timeout=20)
            assert won.status_code in (302, 303) and won.headers["location"].startswith("/web/")
            assert lost.status_code == (409 if winner == "oauth" else 303)
            if winner == "password":
                assert lost.headers["location"] == "/web/register"

            async with async_session_maker() as session:
                users = list((await session.scalars(select(User).where(func.lower(User.email) == address))).all())
                linked = list(
                    (
                        await session.scalars(
                            select(SocialAuthBinding).where(SocialAuthBinding.provider_subject == subject)
                        )
                    ).all()
                )
            assert len(users) == 1
            assert users[0].username == (password_username if winner == "password" else oauth_username)
            assert len(await TenantUserManager().web_memberships(users[0].id)) == 1
            assert [row.user_id for row in linked] == ([users[0].id] if winner == "oauth" else [])
            async with async_session_maker() as session:
                spaces = list(
                    (
                        await session.scalars(
                            select(Tenant.name).where(Tenant.name.in_((password_workspace, oauth_workspace)))
                        )
                    ).all()
                )
            assert spaces == [oauth_workspace if winner == "oauth" else password_workspace]
            weaker = oauth_client if winner == "password" else password_client
            assert (await weaker.get("/web/settings?tab=account", follow_redirects=False)).status_code != 200
    finally:
        for event in release.values():
            event.set()
        if pending_tasks:
            await asyncio.gather(*pending_tasks.values(), return_exceptions=True)
        async with async_session_maker() as session:
            users = list((await session.scalars(select(User).where(func.lower(User.email) == address))).all())
        await _cleanup(*users)
        async with async_session_maker() as session:
            assert (
                await session.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == address))
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(SocialAuthBinding)
                    .where(SocialAuthBinding.provider_subject == subject)
                )
                == 0
            )


async def test_p23_t18_migration_refuses_preexisting_case_collisions():
    """Transactional, isolated-schema-only rehearsal; no normalization/backfill."""
    from sqlalchemy import inspect

    from app.core.config import settings
    from app.models import PlatformRole
    from app.types import PlatformRoleType

    assert settings.DB_SCHEMA == "test_schema"
    migration = next(
        rev.module
        for rev in ScriptDirectory.from_config(Config("alembic.ini")).walk_revisions()
        if rev.path.endswith("p23t18_social_identity.py")
    )
    role = await PlatformRole.objects.get_by_codename(PlatformRoleType.USER)
    nonce = secrets.token_hex(8)
    addresses = [f"T18Guard{nonce}@example.com", f"t18guard{nonce}@example.com"]
    async with async_session_maker() as session:
        # The named disposable schema has no retained sign-in bindings.
        assert await session.scalar(select(func.count()).select_from(SocialAuthBinding)) == 0
        connection = await session.connection()

        def rehearse(conn):
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                assert not inspect(conn).has_table("social_auth_bindings", schema=settings.DB_SCHEMA)
                for idx, email in enumerate(addresses):
                    conn.execute(
                        User.__table__.insert().values(
                            username=f"t18guard{nonce}{idx}",
                            email=email,
                            hashed_password="synthetic-only",
                            role_id=role.id,
                            is_active=True,
                        )
                    )
                with pytest.raises(RuntimeError, match="1 case-insensitive collision groups"):
                    migration.upgrade()
                # Failure occurs before any new identity table/index or address rewrite.
                assert not inspect(conn).has_table("social_auth_bindings", schema=settings.DB_SCHEMA)
                observed = conn.execute(select(User.email).where(func.lower(User.email) == addresses[1])).scalars()
                assert set(observed) == set(addresses)

        await connection.run_sync(rehearse)
        await session.rollback()
    async with async_session_maker() as session:
        assert (
            await session.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == addresses[1]))
            == 0
        )
        assert await session.scalar(select(func.count()).select_from(SocialAuthBinding)) == 0
