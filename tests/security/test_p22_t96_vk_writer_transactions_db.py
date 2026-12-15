"""T96.C4: real VK transactions, synthetic personal row, no live transport or grants."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event, literal_column, select, text
from sqlalchemy.orm import Session

from app.core.database import async_session_maker
from app.models import Role, User, UserCredential
from app.services.social import vk_authority_epoch as epoch
from app.services.social import vk_oauth
from app.types import PlatformRoleType
from scripts.rehearse_task_fence import _check_target
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
_META = {"user_id": 91, "scope": "wall", "refresh_available": True}
_URL = "https://vk.invalid/renew"


class _AbortRotation(Exception):
    """Stop only this synthetic row after UPDATE, before commit."""


async def _login(owner, lifetime):
    result = await vk_oauth._store_vault_token(
        user_id=owner,
        access_token="synthetic-login",
        refresh_token="synthetic-refresh",
        expires_in=lifetime,
        meta={"user_id": 91, "scope": "wall"},
    )
    assert result is None


@pytest.fixture
async def owner():
    if require_isolated_schema() != "t12_drill":
        pytest.skip("requires private T96 t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == ["0176"]
    role = await Role.objects.get_by_codename(PlatformRoleType.USER)
    name = f"t96c4_{uuid4().hex}"
    user = await User.objects.create_user(name, uuid4().hex, email=f"{name}@example.invalid", role_id=role.id)
    try:
        await _login(user.id, -60)
        yield user.id
    finally:
        # Only the actor created here; the FK removes its synthetic credential too.
        await User.objects.delete_by_id(user.id)
        async with async_session_maker() as db:
            assert await db.scalar(select(User.id).where(User.id == user.id)) is None
            assert await db.scalar(select(UserCredential.id).where(UserCredential.user_id == user.id)) is None


def _projection(owner):
    # Compare versions only inside this disposable cluster. Never select secrets for assertions.
    return select(
        UserCredential.id, UserCredential.meta, UserCredential.expires_at, literal_column("xmin::text").label("version")
    ).where(UserCredential.user_id == owner, UserCredential.platform == "vk", UserCredential.kind == "user_token")


async def _committed(owner):
    async with async_session_maker() as db:
        return (await db.execute(_projection(owner))).one()


@pytest.mark.parametrize("outcome", ["rotation", "superseded", "rollback"])
async def test_vk_committed_claim_is_not_a_private_receipt(owner, monkeypatch, outcome):
    original = await _committed(owner)
    assert original.meta == _META and original.expires_at < datetime.now(timezone.utc)
    pending = replacement = None
    calls = 0

    async def resolve(platform, *, kinds):
        assert platform == "vk" and kinds == ("service_token",)
        return None

    async def catalog(platform):
        assert platform == "vk"
        return {"oauth_token_url": _URL}

    async def respond(request):
        nonlocal pending, replacement, calls
        calls += 1
        assert request.method == "POST" and str(request.url) == _URL
        assert pending is None
        pending = await _committed(owner)
        if outcome == "superseded":
            # Same row and subject, new login committed while renewal awaits its response.
            await _login(owner, 1800)
            replacement = await _committed(owner)
        return httpx.Response(
            200, json={"access_token": "synthetic-rotated", "refresh_token": "synthetic-new", "expires_in": 3600}
        )

    def client(*, timeout, follow_redirects):
        assert timeout == 1 and follow_redirects is False
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    settings = SimpleNamespace(VK_APP_ID="63", VK_REQUEST_TIMEOUT=1, VK_OAUTH_ALLOWED_HOSTS="vk.invalid")
    monkeypatch.setattr(vk_oauth, "settings", settings)
    monkeypatch.setattr(vk_oauth, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr(vk_oauth, "resolve_token", resolve)
    monkeypatch.setattr(vk_oauth, "load_platform_config", catalog)

    def abort_after_update(session, _context):
        if pending is None or not any(
            isinstance(row, UserCredential) and row.id == original.id for row in session.dirty
        ):
            return
        staged = session.connection().execute(_projection(owner)).one()
        assert staged.version != pending.version and staged.meta == _META
        assert staged.expires_at > datetime.now(timezone.utc)
        raise _AbortRotation

    if outcome == "rollback":
        event.listen(Session, "after_flush", abort_after_update)
        try:
            with pytest.raises(_AbortRotation):
                await vk_oauth.refresh_user_token(owner)
        finally:
            event.remove(Session, "after_flush", abort_after_update)
        # A failed final write must not permit a second provider call.
        assert await vk_oauth.refresh_user_token(owner) is None
    elif outcome == "superseded":
        assert await vk_oauth.refresh_user_token(owner) is None
    else:
        assert type(await vk_oauth.refresh_user_token(owner)) is str

    assert calls == 1
    assert pending is not None and pending.id == original.id and pending.version != original.version
    assert pending.expires_at == original.expires_at
    marker = pending.meta["refresh_attempt"]
    assert pending.meta == {**_META, "refresh_attempt": marker}
    final = await _committed(owner)
    if outcome == "rollback":
        assert final == pending
    else:
        assert final.id == original.id and final.version != pending.version
        assert final.meta == _META and final.expires_at > datetime.now(timezone.utc)
        if outcome == "superseded":
            assert final == replacement  # includes xmin; even a same-value rewrite fails

    # Synthetic comparator input only: no workspace grant is issued or inferred.
    pin = epoch.Authority(
        tenant_id=74,
        principal_id=owner,
        credential_id=original.id,
        owner_user_id=owner,
        subject_id=91,
        app_id="63",
        mode="user",
        session_epoch=UUID(int=11),
        grant_epoch=UUID(int=16),
        active=True,
        scopes=frozenset({"wall"}),
        method_profile_sha256="b" * 64,
    )
    claim = epoch.RefreshClaim(original.id, **marker)
    assert epoch._complete(pin) and epoch._pending(claim, original.id)
    assert epoch.compare_refresh(pin, claim, None) is epoch.Continuity.HOLD
