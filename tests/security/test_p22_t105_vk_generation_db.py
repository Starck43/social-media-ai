"""T105: exercise real transactions on an isolated socket and synthetic personal rows only."""

from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, select, text, update
from sqlalchemy.orm import Session

from app.core.database import async_session_maker
from app.integrations.catalog.task_capabilities import Direction, ResourceKind
from app.integrations.task_resources import ResolutionIssue, ResourceSelection, ScopedResource, resolve_task_resource
from app.models import Source, UserCredential
from app.models.managers.user_credential_manager import user_credentials
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social import vk_oauth
from app.services.social.vk_access import VKSelection
from app.services.social.vk_connections import without_vk_renewal
from app.types import SourceType
from app.utils.crypto import encrypt_secret
from migrations.versions import p22t105_vk_generation as edge
from scripts.rehearse_task_fence import _check_target
from tests.shared.platform_catalog import shared_platform
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
_GENERATION = UserCredential.__table__.c.vk_search_generation
_URL = "https://vk.invalid/renew"


@pytest.fixture(autouse=True)
async def disposable():
    if require_isolated_schema() != "t12_drill":
        pytest.skip("requires private T105 t12_drill")
    async with async_session_maker() as db:
        await _check_target(db)
        assert (await db.scalars(text("SELECT version_num FROM t12_drill.alembic_version"))).all() == [edge.revision]


def _row(owner):
    return select(UserCredential.id, UserCredential.meta, UserCredential.is_active, _GENERATION).where(
        UserCredential.user_id == owner
    )


async def _read(owner):
    # New session for each observation; a flushed generation must not escape a rollback.
    async with async_session_maker() as db:
        return (await db.execute(_row(owner))).one_or_none()


async def _login(owner, lifetime=3600):
    result = await vk_oauth._store_vault_token(
        user_id=owner,
        access_token="synthetic-login",
        refresh_token="synthetic-refresh",
        expires_in=lifetime,
        meta={"user_id": 91, "scope": "vkid.personal_info"},
    )
    assert result is None
    row = await _read(owner)
    assert isinstance(row.vk_search_generation, UUID)
    return row


class _AbortBeforeCommit(Exception):
    pass


@pytest.mark.parametrize("outcome", ["rotated", "failed", "superseded", "revoked", "rollback"])
async def test_generation_tracks_the_committed_winner(workspace, monkeypatch, outcome):
    owner = workspace.user.id
    first = await _login(owner, -60)
    pending = replacement = None
    calls = 0

    async def resolve(platform, *, kinds):
        assert platform == "vk" and kinds == ("service_token",)
        return None

    async def catalog(platform):
        assert platform == "vk"
        return {"oauth_token_url": _URL}

    async def respond(request):
        nonlocal calls, pending, replacement
        calls += 1
        assert request.method == "POST" and str(request.url) == _URL
        assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
        pending = await _read(owner)
        assert pending.meta["refresh_attempt"]["state"] == "pending"
        assert pending.vk_search_generation is None
        if outcome == "failed":
            return httpx.Response(503)
        if outcome == "superseded":
            replacement = await _login(owner)
        if outcome == "revoked":
            await user_credentials.update_by_id(first.id, is_active=False)
            replacement = await _read(owner)
        return httpx.Response(200, json={"access_token": "synthetic-new", "expires_in": 3600})

    def client(*, timeout, follow_redirects):
        assert timeout == 1 and follow_redirects is False
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)

    config = SimpleNamespace(VK_APP_ID="63", VK_REQUEST_TIMEOUT=1, VK_OAUTH_ALLOWED_HOSTS="vk.invalid")
    monkeypatch.setattr(vk_oauth, "settings", config)
    monkeypatch.setattr(vk_oauth, "httpx", SimpleNamespace(AsyncClient=client))
    monkeypatch.setattr(vk_oauth, "resolve_token", resolve)
    monkeypatch.setattr(vk_oauth, "load_platform_config", catalog)

    def rollback(session, _context):
        if pending is None or not any(isinstance(row, UserCredential) and row.id == first.id for row in session.dirty):
            return
        staged = session.connection().execute(_row(owner)).one()
        assert isinstance(staged.vk_search_generation, UUID)
        assert staged.vk_search_generation != first.vk_search_generation
        raise _AbortBeforeCommit

    if outcome == "rollback":
        event.listen(Session, "after_flush", rollback)
        try:
            with pytest.raises(_AbortBeforeCommit):
                await vk_oauth.refresh_user_token(owner)
        finally:
            event.remove(Session, "after_flush", rollback)
        assert await vk_oauth.refresh_user_token(owner) is None
    else:
        result = await vk_oauth.refresh_user_token(owner)
        if outcome == "rotated":
            assert isinstance(result, str)
        else:
            assert result is None

    final = await _read(owner)
    assert calls == 1 and pending is not None and pending.id == first.id == final.id
    if outcome in ("rotated", "superseded"):
        assert isinstance(final.vk_search_generation, UUID)
        assert final.vk_search_generation != first.vk_search_generation
        assert "refresh_attempt" not in final.meta
    else:
        assert final.vk_search_generation is None
    if outcome == "rollback":
        assert final == pending
    elif outcome == "failed":
        assert final.meta["refresh_attempt"]["state"] == "failed"
    elif outcome in ("revoked", "superseded"):
        assert final == replacement and final.is_active is (outcome != "revoked")


async def test_same_row_rewrites_and_reattach_invalidate_previous_generation(workspace):
    owner = workspace.user.id
    original = await _login(owner)
    generations = {original.vk_search_generation}
    for values in (
        {"meta": {**original.meta, "history_epoch": "synthetic"}},
        {"secret_encrypted": encrypt_secret("synthetic-login")},
        {"meta": original.meta},
    ):
        await user_credentials.update_by_id(original.id, **values)
        row = await _read(owner)
        assert isinstance(row.vk_search_generation, UUID) and row.vk_search_generation not in generations
        generations.add(row.vk_search_generation)

    table = UserCredential.__table__
    async with async_session_maker() as db, db.begin():
        await db.execute(update(table).where(table.c.id == original.id).values(label=table.c.label))
    rewritten = await _read(owner)
    assert isinstance(rewritten.vk_search_generation, UUID) and rewritten.vk_search_generation not in generations
    generations.add(rewritten.vk_search_generation)
    await user_credentials.update_by_id(original.id, is_active=False)
    assert (await _read(owner)).vk_search_generation is None
    await user_credentials.update_by_id(original.id, is_active=True)
    active = await _read(owner)
    assert isinstance(active.vk_search_generation, UUID) and active.vk_search_generation not in generations
    assert await user_credentials.delete_by_id(original.id)
    assert await _read(owner) is None
    attached = await _login(owner)
    assert attached.id != original.id
    assert attached.vk_search_generation not in generations | {active.vk_search_generation}


@pytest.mark.parametrize(
    ("platform", "kind", "meta"),
    [
        ("vk", "oauth_pending", {"tenant_id": 1}),
        ("telegram", "session", {}),
        ("vk", "user_token", None),
        ("vk", "user_token", {"refresh_failed_at": None}),
        ("vk", "user_token", {"refresh_attempt": {"state": "unreadable"}}),
    ],
)
async def test_unrelated_or_uncertain_rows_have_no_generation(workspace, platform, kind, meta):
    owner = workspace.user.id
    await user_credentials.create(
        user_id=owner, platform=platform, kind=kind, meta=meta, secret_encrypted=encrypt_secret("synthetic")
    )
    assert (await _read(owner)).vk_search_generation is None


async def test_private_search_remains_unavailable_after_login(workspace):
    actor, tenant = workspace.user.id, workspace.tenants[0].id
    login = await _login(actor)
    # Explicit synthetic application profile for the shared control only.
    # Neither this metadata nor the test login is private SEARCH authority.
    await user_credentials.update_by_id(
        login.id,
        meta={
            **login.meta,
            "vk_method_grants": ["newsfeed.search"],
            "vk_method_scopes": {"newsfeed.search": ["vkid.personal_info"]},
        },
    )
    credential = await _read(actor)
    assert isinstance(credential.vk_search_generation, UUID)
    assert credential.vk_search_generation != login.vk_search_generation

    async def resolve(source_id):
        async with async_session_maker() as db:
            return await resolve_task_resource(
                db,
                tenant_id=tenant,
                actor_id=actor,
                capability_id="vk.posts.read",
                direction=Direction.READ,
                selection=ResourceSelection(
                    ResourceKind.SOCIAL_SOURCE, source_id, vk_access=VKSelection("user", credential.id)
                ),
                canonical_vk=True,
            )

    with workspace.scope(), without_vk_renewal():
        card = await task_service.create(CreateTask(title="Synthetic search"))
        async with async_session_maker() as db, db.begin():
            source = Source(
                tenant_id=tenant,
                platform_id=(await shared_platform()).id,
                name="Synthetic query",
                source_type=SourceType.SEARCH,
                external_id="t105-synthetic",
                owner_user_id=actor,
                params={"query": "synthetic"},
                is_active=True,
            )
            db.add(source)
            await db.flush()
            source_id = source.id

        # Existing canonical metadata resolution for a shared source is the
        # positive control. It is not evidence of an actual provider grant.
        assert isinstance(await resolve(source_id), ScopedResource)
        async with async_session_maker() as db, db.begin():
            (await db.get(Source, source_id)).owner_card_id = card.id
        async with async_session_maker() as db:
            private = await db.get(Source, source_id)
            assert private.lane_private and not private.is_active
        assert (await _read(actor)).vk_search_generation == credential.vk_search_generation
        assert await resolve(source_id) is ResolutionIssue.UNAVAILABLE
        assert (await _login(actor)).vk_search_generation != credential.vk_search_generation
        assert await resolve(source_id) is ResolutionIssue.UNAVAILABLE


async def test_populated_generation_holds_inverse(workspace):
    original = await _login(workspace.user.id)

    def refuse(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="Existing VK credential generations prevent downgrade"):
                edge.downgrade()

    async with async_session_maker() as db, db.begin():
        await (await db.connection()).run_sync(refuse)
    assert await _read(workspace.user.id) == original
