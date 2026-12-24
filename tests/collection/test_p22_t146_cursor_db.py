"""PostgreSQL test_schema test for Source.objects.update_collection_cursor (P22-T146)."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.core.database import async_session_maker
from app.models import Platform, Source
from app.types import PlatformType, SourceType

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_update_collection_cursor_merges_isolates_and_caps(workspace):
    with workspace.scope():
        await _exercise_cursor(workspace.tenants[0].id)


async def _exercise_cursor(tenant_id):
    suffix = secrets.token_hex(4)
    source_id = None
    platform_id = None
    created_platform = False
    try:
        async with async_session_maker() as session, session.begin():
            from sqlalchemy import select

            platform = await session.scalar(select(Platform).where(Platform.platform_type == PlatformType.VK))
            if platform is None:
                platform = Platform(
                    name=f"VK-{suffix}",
                    platform_type=PlatformType.VK,
                    params={"api_base_url": "https://api.vk.com/method", "api_version": "5.199"},
                    is_active=True,
                )
                session.add(platform)
                await session.flush()
                created_platform = True
            platform_id = platform.id

            source = Source(
                tenant_id=tenant_id,
                platform_id=platform_id,
                name=f"src-{suffix}",
                source_type=SourceType.SEARCH,
                external_id=f"search:{suffix}",
                params={"query": "дизайнер", "telegram_authorization": {"grant_id": 1}},
            )
            session.add(source)
            await session.flush()
            source_id = source.id

        # 1. Overlapping intervals merge; unrelated params stay untouched.
        await Source.objects.update_collection_cursor(
            source_id,
            "k1",
            covered_from=datetime(2026, 12, 10, tzinfo=timezone.utc),
            covered_to=datetime(2026, 12, 20, 23, 59, 59, tzinfo=timezone.utc),
        )
        await Source.objects.update_collection_cursor(
            source_id,
            "k1",
            covered_from=datetime(2026, 12, 1, tzinfo=timezone.utc),
            covered_to=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        )
        async with async_session_maker() as session:
            row = await session.get(Source, source_id)
            assert row.params["query"] == "дизайнер"
            assert row.params["telegram_authorization"] == {"grant_id": 1}
            assert row.params["_collection_cursors"]["k1"] == {
                "covered_from": "2026-12-01T00:00:00+00:00",
                "covered_to": "2026-12-24T10:00:00+00:00",
            }

        # 2. Disjoint earlier interval does NOT bridge the uncovered gap.
        await Source.objects.update_collection_cursor(
            source_id,
            "k1",
            covered_from=datetime(2026, 11, 1, tzinfo=timezone.utc),
            covered_to=datetime(2026, 11, 10, tzinfo=timezone.utc),
        )
        async with async_session_maker() as session:
            row = await session.get(Source, source_id)
            assert row.params["_collection_cursors"]["k1"] == {
                "covered_from": "2026-11-01T00:00:00+00:00",
                "covered_to": "2026-11-10T00:00:00+00:00",
            }

        # 3. Capping retains newest entries by covered_to.
        base = datetime(2026, 12, 1, tzinfo=timezone.utc)
        for i in range(4):
            await Source.objects.update_collection_cursor(
                source_id,
                f"cap{i}",
                covered_from=base,
                covered_to=base + timedelta(days=i + 1),
                max_entries=2,
            )
        async with async_session_maker() as session:
            row = await session.get(Source, source_id)
            assert set(row.params["_collection_cursors"].keys()) == {"cap2", "cap3"}
    finally:
        async with async_session_maker() as session, session.begin():
            if source_id is not None:
                await session.execute(delete(Source).where(Source.id == source_id))
            if created_platform and platform_id is not None:
                await session.execute(delete(Platform).where(Platform.id == platform_id))


async def test_cursor_rejects_foreign_workspace(workspace, vk_sources):
    with workspace.scope(1):
        await Source.objects.update_collection_cursor(
            vk_sources[0],
            "foreign",
            covered_from=datetime(2026, 12, 1, tzinfo=timezone.utc),
            covered_to=datetime(2026, 12, 2, tzinfo=timezone.utc),
        )
    async with async_session_maker() as db:
        assert (await db.get(Source, vk_sources[0])).params == {}


@pytest.mark.parametrize("change", ["owner", "grant", "inactive"])
async def test_stale_cursor_cannot_advance_a_changed_binding(workspace, vk_sources, change):
    source_id = vk_sources[0]
    async with async_session_maker() as db, db.begin():
        source = await db.get(Source, source_id)
        observed = Source.objects.collection_cursor_identity(source)
        if change == "owner":
            source.owner_user_id = workspace.user.id
        elif change == "grant":
            source.params = {"telegram_authorization": {"grant_id": 17, "authorization_revision": 4}}
        else:
            source.is_active = False
    with workspace.scope():
        await Source.objects.update_collection_cursor(
            source_id,
            "stale",
            expected_identity=observed,
            covered_from=datetime(2026, 12, 1, tzinfo=timezone.utc),
            covered_to=datetime(2026, 12, 2, tzinfo=timezone.utc),
        )
    async with async_session_maker() as db:
        assert "_collection_cursors" not in (await db.get(Source, source_id)).params
