"""P23-T18 acceptance with real PostgreSQL and synthetic OAuth responses only."""

from __future__ import annotations

import io
import secrets
from urllib.parse import parse_qs, urlsplit

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from PIL import Image
from sqlalchemy import func, select, update

from app.core.database import async_session_maker
from app.models import SocialAuthBinding, User
from app.models.managers.tenant_manager import TenantUserManager
from app.services.auth import social_login
from tests.web.test_web_settings import _cleanup, _client, _csrf, _register


async def test_p23_t18_identity_and_portrait_persistence(monkeypatch):
    """Real user/workspace/identity constraints, HTTP cookie and avatar ownership."""
    import pytest

    nonce = secrets.token_hex(8)
    subject = f"t18-{nonce}"
    new_subject = f"t18-new-{nonce}"
    new_username = f"t18new{nonce}"
    new_email = f"{new_username}@example.com"
    owner = other = new_user = None
    identity = None

    monkeypatch.setattr(social_login.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_ID", "synthetic-signin-client")
    monkeypatch.setattr(social_login.settings, "GOOGLE_AUTH_CLIENT_SECRET", "synthetic-signin-secret")

    async def exchange(**kwargs):
        pending = social_login.social_auth_state_store.consume(
            kwargs["state"], provider_id=kwargs["provider_id"], browser_session_id=kwargs["browser_session_id"]
        )
        return identity, pending

    monkeypatch.setattr(social_login, "exchange_social_identity", exchange)

    async def oauth(client, mode):
        path = (
            "/web/settings?tab=account" if mode == "link" else "/web/register" if mode == "register" else "/web/login"
        )
        csrf = await _csrf(client, path)
        start = await client.post(
            "/web/auth/oauth/google/start", data={"_csrf": csrf, "mode": mode}, follow_redirects=False
        )
        assert start.status_code == 303
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        callback = await client.get(
            "/web/auth/oauth/google/callback", params={"state": state, "code": "synthetic-code"}, follow_redirects=False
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
            identity = social_login.SocialAuthIdentity("google", subject, owner.email.lower(), "t18", "T18")

            # The local email cannot authenticate this new external identity.
            assert (await oauth(third, "login")).headers["location"] == "/web/login"
            assert (await oauth(third, "register")).headers["location"] == "/web/login"
            assert not await signed_in(third) and not await bindings()

            # Owner authenticated by password; explicit link is stored exactly once.
            assert (await oauth(first, "link")).headers["location"].endswith("#account-security")
            assert (await oauth(first, "link")).headers["location"].endswith("#account-security")
            assert [(row.user_id, row.provider_subject) for row in await bindings()] == [(owner.id, subject)]
            assert 'action="/web/auth/oauth/google/start"' not in (await first.get("/web/settings?tab=account")).text
            assert 'action="/web/auth/oauth/google/start"' in (await second.get("/web/settings?tab=account")).text
            await oauth(second, "link")
            assert [(row.user_id, row.provider_subject) for row in await bindings()] == [(owner.id, subject)]

            # Valid image is private to the caller; reset restores initials.
            payload = io.BytesIO()
            Image.new("RGB", (16, 16), "#579496").save(payload, "PNG")
            csrf = await _csrf(first, "/web/settings?tab=account")
            portrait_url = "/web/settings/account/avatar"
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
            identity = social_login.SocialAuthIdentity("google", subject, other.email.lower(), "t18", "T18")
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
            identity = social_login.SocialAuthIdentity("google", new_subject, new_email, new_username, "T18 new")
            async with await _client() as sign_up:
                await oauth(sign_up, "register")
                new_user = await User.objects.get(email=new_email)
                assert new_user is not None and await signed_in(sign_up)
                assert len(await TenantUserManager().web_memberships(new_user.id)) == 1
            async with await _client() as repeat:
                assert (await oauth(repeat, "register")).headers["location"] == "/web/login"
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
