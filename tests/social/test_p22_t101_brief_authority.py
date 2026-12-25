"""Current signed writer and authority after a second private PostgreSQL session commits."""

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import Job, MorningBriefSettings, NotificationReceipt, Platform, Source, Tenant, TenantUser
from app.models.billing.billing import PersonalBillingAccount
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.social import brief_writer, native_morning_brief
from app.services.social import protected_brief_handoff as protected
from app.types import PlatformType, SourceType
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_brief_custody_db import BEFORE, DEFINITION, DUE
from tests.social.test_p22_t98_protected_brief_db import _alias, _enroll, _review
from tests.social.test_p22_t98_protected_brief_db import lane as lane
from tests.social.test_p22_t98_protected_brief_db import protected_target as protected_target

__all__ = ["brief_world", "lane", "personal_world", "protected_target"]
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def named_protected_schema():
    if settings.DB_SCHEMA != "t98_protected_drill":
        pytest.skip("requires the named private protected rehearsal")


async def _inspect(db, case, alias):
    return await protected._reviewable(db, case.tenant, case.user, alias.id, DUE, BEFORE)


@pytest.mark.parametrize("change", ["alias", "holder", "membership"])
async def test_review_rejects_stale_brief_owner_or_definition(lane, change):
    alias, _ = await _alias(lane)
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            cached = await reader.get(type(alias), alias.id)
            workspace = await reader.get(Tenant, lane.tenant)
            member = await reader.get(TenantUser, lane.world.memberships[0].id)
            async with async_session_maker() as writer, writer.begin():
                if change == "alias":
                    (await writer.get(type(alias), alias.id)).dry_run = True
                elif change == "holder":
                    (await writer.get(Tenant, lane.tenant)).plan_holder_user_id = lane.world.users[1].id
                else:
                    (await writer.get(TenantUser, member.id)).role_id = lane.world.roles["viewer"].id
            assert not cached.dry_run and workspace.plan_holder_user_id == lane.user
            assert member.role_id == lane.world.roles["owner"].id
            with pytest.raises(PermissionError):
                await _inspect(reader, lane, alias)
            assert await reader.get(MorningBriefWriter, (lane.tenant, lane.user)) is None


async def test_review_uses_current_locked_payer(lane):
    alias, _ = await _alias(lane)
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            cached = await reader.get(PersonalBillingAccount, lane.accounts[0])
            old = (await _review(lane, alias))["confirmation"]
            await PersonalBillingAccount.objects.configure_self("2.00")
            fresh = (await _review(lane, alias))["confirmation"]
            assert cached.daily_limit_usd == 1
            *_, stamp = await _inspect(reader, lane, alias)
            protected._check_confirmation(fresh, stamp)
            with pytest.raises(protected.ProtectedBriefHeld):
                protected._check_confirmation(old, stamp)


async def test_alias_revision_is_selected_with_the_exclusive_lock(lane):
    alias, _ = await _alias(lane)
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            with observed_sql() as statements:
                task, schedule, prior, proof, stamp = await _inspect(reader, lane, alias)
            versions = [query for query in statements if "agent_tasks.xmin::text" in query]
            assert len(versions) == 1
            assert "FOR UPDATE NOWAIT" in versions[0] and "agent_tasks.payload" in versions[0]
            assert "agent_tasks.job_type" in versions[0] and "agent_tasks.tenant_id" in versions[0]
            version = await reader.scalar(
                text("SELECT xmin::text FROM t98_protected_drill.agent_tasks WHERE id=:id"), {"id": alias.id}
            )
            assert stamp == protected._confirmation_stamp(task, schedule, DUE, prior, proof, version)


@pytest.mark.parametrize("change", ["job", "personal_receipt"])
async def test_old_publication_can_lose_its_proof_before_review(lane, change):
    alias, event = await _alias(lane, predecessor=True)
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            job = await reader.scalar(select(Job).filter_by(tenant_id=lane.tenant, agent_task_id=alias.id))
            query = select(NotificationReceipt).filter_by(notification_id=event, user_id=lane.user)
            receipt = await reader.scalar(query)
            async with async_session_maker() as writer, writer.begin():
                if change == "job":
                    (await writer.get(Job, job.id)).result = {}
                else:
                    (await writer.scalar(query)).dismissed_at = BEFORE
            assert job.result["notification_id"] == event and receipt.dismissed_at is None
            with pytest.raises(PermissionError, match="brief_writer_receipt_"):
                await _inspect(reader, lane, alias)


@pytest.mark.parametrize("change", ["writer", "settings", "alias"])
async def test_enrolled_brief_cannot_reuse_cached_authority(lane, change):
    alias, _ = await _alias(lane)
    sid = await _enroll(lane, alias)
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            cached = await reader.get(type(alias), alias.id)
            row = await reader.get(MorningBriefSettings, sid)
            selected = await reader.get(MorningBriefWriter, (lane.tenant, lane.user))
            if change == "writer":
                await native_morning_brief.save_settings(
                    user_id=lane.user, expected_revision=1, enabled=False, inbox_consent=False, **DEFINITION
                )
            else:
                async with async_session_maker() as writer, writer.begin():
                    if change == "settings":
                        (await writer.get(MorningBriefSettings, sid)).revision += 1
                    else:
                        (await writer.get(type(alias), alias.id)).dry_run = True
            assert row.revision == selected.generation == 1 and selected.writer == "native" and not cached.dry_run
            await native_morning_brief._admission_fence(reader, lane.tenant, lane.user, protected=True)
            current = await brief_writer.get_writer(reader, lane.tenant, lane.user, settings_id=sid)
            if change == "writer":
                assert (current.writer, current.generation, current.next_due_at) == ("hold", 2, None)
            with pytest.raises(PermissionError):
                await brief_writer._pair(reader, current, writer="native")


async def test_native_exclusion_checks_current_signed_fields_only(lane):
    alias, _ = await _alias(lane)
    other = lane.world.users[1].id
    with owner_scope(lane.world):
        async with async_session_maker() as reader:
            cached = await reader.get(type(alias), alias.id)
            await native_morning_brief._require_no_legacy(reader, lane.tenant, other)
            async with async_session_maker() as writer, writer.begin():
                (await writer.get(type(alias), alias.id)).payload = {}
            assert cached.payload == alias.payload
            with observed_sql() as statements, pytest.raises(PermissionError, match="legacy_history_unresolved"):
                await native_morning_brief._require_no_legacy(reader, lane.tenant, other)
            reads = [q for q in statements if "FROM t98_protected_drill.agent_tasks" in q]
            assert len(reads) == 1 and "agent_tasks.payload" in reads[0] and "agent_tasks.launch_key" not in reads[0]


async def test_review_stops_at_broken_guard_before_alias_resolution(lane):
    alias, _ = await _alias(lane)
    with owner_scope(lane.world):
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await db.execute(text("ALTER TABLE t98_protected_drill.jobs DISABLE TRIGGER maintenance_admission_fence"))
            with observed_schedule_imports() as imports, pytest.raises(RuntimeError, match="maintenance guard missing"):
                await _inspect(db, lane, alias)
            assert imports == []
            await point.rollback()
            assert (await _inspect(db, lane, alias))[0].id == alias.id


@pytest.mark.parametrize("owner_only", [False, True])
async def test_inactive_source_link_still_holds_protected_review(lane, owner_only):
    from app.services.collection.schedule_sources import add_schedule_sources

    alias, _ = await _alias(lane)
    platform = await Platform.objects.get(platform_type=PlatformType.VK)
    with owner_scope(lane.world):
        async with async_session_maker() as db, db.begin():
            source = Source(
                tenant_id=lane.tenant,
                platform_id=platform.id,
                name="Inactive synthetic link",
                source_type=SourceType.PUBLIC,
                external_id=f"{lane.world.tag}-brief-disabled",
                owner_task_id=alias.id if owner_only else None,
                params={},
                is_active=False,
            )
            db.add(source)
            await db.flush()
            if not owner_only:
                assert await add_schedule_sources(alias.id, [source.id], session=db) == 1
        with pytest.raises(protected.ProtectedBriefHeld):
            await _review(lane, alias)
