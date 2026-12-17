"""Canonical vault CRUD on the dormant schema, in a named throwaway PG cluster."""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import PlatformRole, User, UserCredential
from app.models.managers.user_credential_manager import user_credentials
from app.services.social.vk_oauth import _store_vault_token
from tests.support.schema_guard import require_isolated_schema

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def dormant_target(monkeypatch):
    if not (root := os.environ.get("T105_DORMANT_ROOT")):
        pytest.skip("dedicated dormant-schema fixture not requested")
    base = Path(root).resolve(strict=True)
    url = make_url(settings.POSTGRES_URL)
    assert base.name.startswith("t105-dormant-")
    assert url.host is None and url.password is None and url.query["host"] == str(base / "socket")
    assert url.database in {"t105_dormant_control", "t105_dormant_migrated", "t105_dormant_metadata"}
    assert require_isolated_schema() == "t12_drill"
    async with async_session_maker() as db:
        assert await db.scalar(
            text(
                "SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = '' "
                "AND current_setting('cluster_name') = 't105_dormant_fixture'"
            )
        )
        assert Path(await db.scalar(text("SHOW data_directory"))).resolve() == base / "data"
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    return url.database != "t105_dormant_control"


@pytest.fixture
async def dormant_user_id(dormant_target):
    # The physical target is checked before any seed writes. The personal
    # vault needs only an active user, not a workspace or tenant membership.
    tag = f"t105-dormant-{uuid4().hex}"
    async with async_session_maker() as db, db.begin():
        role_id = (await db.scalars(select(PlatformRole.id).where(PlatformRole.codename == "user"))).one()
        owner = User(username=tag, email=f"{tag}@example.invalid", hashed_password="synthetic", role_id=role_id)
        db.add(owner)
        await db.flush()
        user_id = owner.id
    try:
        yield user_id
    finally:
        async with async_session_maker() as db, db.begin():
            # The credential is owned by this synthetic user and cascades.
            await db.execute(delete(User).where(User.id == user_id))


async def _read_vault(user_id, *, prepared):
    # A fresh ordinary ORM read and a narrow direct DDL witness on the same row.
    async with async_session_maker() as db:
        row = (
            await db.scalars(select(UserCredential).filter_by(user_id=user_id, platform="vk", kind="user_token"))
        ).one()
        generation = None
        if prepared:
            generation = await db.scalar(
                select(UserCredential.__table__.c.vk_search_generation).where(UserCredential.id == row.id)
            )
        assert "vk_search_generation" not in vars(row)
        return row.id, row.reveal(), row.label, generation


async def test_canonical_vault_writes_change_only_the_requested_fields(dormant_target, dormant_user_id):
    user_id = dormant_user_id
    # Same issuer-independent local storage entry point used by ordinary OAuth,
    # with inert fixture strings; there is no authorization or network exchange.
    await _store_vault_token(user_id=user_id, access_token="fixture-first", refresh_token=None, expires_in=300, meta={})
    row_id, secret, label, generation = await _read_vault(user_id, prepared=dormant_target)
    assert secret == "fixture-first" and label == "VK ID (PKCE)" and generation is None

    await _store_vault_token(
        user_id=user_id, access_token="fixture-second", refresh_token=None, expires_in=300, meta={}
    )
    assert await _read_vault(user_id, prepared=dormant_target) == (row_id, "fixture-second", label, None)
    updated = await user_credentials.update_by_id(row_id, label="fixture ordinary edit")
    assert updated.id == row_id
    assert await _read_vault(user_id, prepared=dormant_target) == (
        row_id,
        "fixture-second",
        "fixture ordinary edit",
        None,
    )


async def test_dormant_metadata_matches_the_nullable_column_and_has_no_guard(dormant_target):
    async with async_session_maker() as db:
        shape = (
            await db.execute(
                text(
                    "SELECT data_type, is_nullable, column_default, is_generated "
                    "FROM information_schema.columns WHERE table_schema = 't12_drill' "
                    "AND table_name = 'user_credentials' AND column_name = 'vk_search_generation'"
                )
            )
        ).one_or_none()
        if dormant_target:
            assert tuple(shape) == ("uuid", "YES", None, "NEVER")
        else:
            assert shape is None
        markers = await db.scalar(
            text(
                "SELECT EXISTS (SELECT FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 't12_drill' "
                "AND c.relname = 'user_credentials' AND t.tgname = 'fence_vk_search_generation') "
                "OR EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 't12_drill' AND p.proname = 'fence_vk_search_generation')"
            )
        )
        assert markers is False
