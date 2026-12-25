"""Synthetic personal inbox receipts across schedule removal, no transport."""

from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, update

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import NotificationReceipt, TenantUser
from app.models.planner import LegacyTaskId, Task
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.reminders import reminder_notifications
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.types import NotificationType
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.shared.fixtures.personal_workspace",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _notice(user, kind, target, key=None):
    return await NotificationReceipt.objects.publish(
        recipient_user_ids=[user.id],
        title="Synthetic notice",
        message="Synthetic content",
        notification_type=NotificationType.REPORT_READY,
        related_entity_type=kind,
        related_entity_id=target,
        dedup_key=key,
    )


async def _rights(event, user):
    delivery = SimpleNamespace(tenant_id=event.tenant_id, user_id=user.id, notification_id=event.id, channel="telegram")
    async with async_session_maker() as db:
        return await reminder_notifications._rights(db, delivery)


@pytest.mark.parametrize("invalid_id", [True, -1, 0, None, "1", 2**31])
async def test_invalid_single_read_never_queries_receipts(personal_world, invalid_id):
    tenant, owner = personal_world.tenants[0], personal_world.users[0]
    with tenant_scope(tenant.id), permission_scope(owner):
        notice = await _notice(owner, None, None)
        inbox = PersonalInbox(owner)
        issued = []

        def trace(conn, cursor, statement, parameters, context, many):
            issued.append(True)

        event.listen(async_engine.sync_engine, "before_cursor_execute", trace)
        try:
            assert not await inbox.read(invalid_id)
            assert await inbox.read_window([notice.id, invalid_id]) == 0
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", trace)
        assert not issued
        (entry,) = await inbox.entries(is_read=False)
        assert entry.event.id == notice.id


async def test_mapped_notices_survive_parking_and_revocation(personal_world):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("Requires the socket-only T85 cluster")
    world = personal_world
    tenant, foreign = world.tenants
    owner, other = world.users[:2]
    with tenant_scope(tenant.id), permission_scope(owner, member_grants=workspace_grants("owner")):
        collision = await task_service.create(CreateTask(title="Unrelated native card"))
        target = await task_service.create(CreateTask(title="Correct card", visibility="private"))
        async with async_session_maker() as db, db.begin():
            db.add(
                LegacyTaskId(tenant_id=tenant.id, legacy_namespace="agent", legacy_id=collision.id, task_id=target.id)
            )
        notices = [await _notice(owner, kind, collision.id) for kind in ("task", "agenttask", "task")]
        invalid = await _notice(owner, "task", collision.id, "task-run:malformed:outcome")
        await _notice(other, "agenttask", collision.id)
    with tenant_scope(foreign.id), permission_scope(owner):
        await _notice(owner, "task", collision.id)
        inbox = PersonalInbox(owner)

        async def compare():
            page, more = await inbox.history(1, size=10)
            assert not more
            assert {e.event.id: e.destination for e in page} == {n.id: f"/web/tasks/{target.id}" for n in notices}
            snapshot = await inbox.snapshot(foreign.id)
            assert snapshot["complete"] and snapshot["unavailable"] == []
            items = [item for item in snapshot["notifications"] if item["kind"] == "notification"]
            assert {item["read_id"] for item in items} == {
                entry.event.id for entry in page if entry.receipt.read_at is None
            }
            assert all(item["workspace_id"] == tenant.id and item["user_id"] == owner.id for item in items)
            assert all(item["destination"] == f"/notifications/open/{item['id']}" for item in items)
            assert not any(item["kind"] == "task" for item in snapshot["notifications"])
            assert not await inbox.read(invalid.id)

        await compare()
        async with without_schedules(seal=True):
            await compare()
            assert await inbox.read_window([notices[0].id, invalid.id]) == 1
        await compare()
        async with async_session_maker() as db, db.begin():
            await db.execute(update(Task).where(Task.id == target.id).values(owner_user_id=other.id, assignee_id=None))
        assert not await inbox.entries()
        assert not await inbox.read(notices[1].id)
    with tenant_scope(tenant.id), permission_scope(other):
        assert len(await PersonalInbox(other).entries()) == 1
        await TenantUser.objects.update_by_id(world.memberships[2].id, role_id=world.roles["viewer"].id)
        assert not await PersonalInbox(other).entries()


@pytest.mark.parametrize("resolution", ["restricted", "unresolved", "mapped"])
async def test_hidden_alias_never_falls_back_to_existing_schedule(personal_world, resolution):
    tenant = personal_world.tenants[0]
    owner, other = personal_world.users[:2]
    with tenant_scope(tenant.id), permission_scope(other, member_grants=workspace_grants("owner")):
        target = await task_service.create(CreateTask(title="Hidden task", visibility="private"))
    with tenant_scope(tenant.id), permission_scope(owner, member_grants=workspace_grants("owner")):
        async with async_session_maker() as db, db.begin():
            old = await create_legacy_schedule(session=db, name="Old reader", job_type="collect", cron_expr="@once")
            db.add(
                LegacyTaskId(
                    tenant_id=tenant.id,
                    legacy_namespace="agent",
                    legacy_id=old.id,
                    resolution=resolution,
                    task_id=target.id if resolution == "mapped" else None,
                )
            )
        notice = await _notice(owner, "task", old.id)
        inbox = PersonalInbox(owner)
        assert not await inbox.entries()
        assert not await inbox.read(notice.id)
        async with async_session_maker() as db:
            receipt = await db.scalar(select(NotificationReceipt).filter_by(notification_id=notice.id))
            assert receipt.read_at is None


async def test_commitment_visibility_at_open_and_dispatch(personal_world):
    tenant = personal_world.tenants[0]
    owner, other = personal_world.users[:2]
    with tenant_scope(tenant.id), permission_scope(owner, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title="Private commitment", visibility="private"))
        notice = await _notice(owner, "commitment_reminder", task.id)
        assert (await _rights(notice, owner)).id == task.id
        denied = await _notice(other, "commitment_reminder", task.id)
        assert await _rights(denied, other) is None
        (entry,) = await PersonalInbox(owner).entries()
        assert entry.destination == f"/web/tasks/{task.id}"
    with tenant_scope(tenant.id), permission_scope(other):
        assert not await PersonalInbox(other).entries()


async def test_signed_brief_cannot_borrow_a_native_identity(personal_world):
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("Requires the socket-only T85 cluster")
    tenant, owner = personal_world.tenants[0], personal_world.users[0]
    with tenant_scope(tenant.id), permission_scope(owner, member_grants=workspace_grants("owner")):
        task = await task_service.create(CreateTask(title="Not a delivery authority"))
        old = await _notice(owner, "social_morning_brief", task.id)
        native = await _notice(owner, "social_morning_brief_v2", task.id)
        async with without_schedules(seal=True):
            assert await _rights(old, owner) is None
            assert await _rights(native, owner) is None


@pytest.mark.parametrize("change", ["foreign", "actor", "revoked", "bypass", "role"])
async def test_issued_link_cannot_reuse_a_previous_identity(personal_world, change):
    from app.services.notifications.attention import schedule_destinations
    from app.types import ActionType

    world = personal_world
    tenant, other = world.tenants
    owner, alternate = world.users[:2]
    with tenant_scope(tenant.id), permission_scope(owner, member_grants=workspace_grants("owner")):
        target = await task_service.create(CreateTask(title="Private", visibility="private"))
        async with async_session_maker() as db, db.begin():
            identity = await task_service.action_actor(db, ActionType.VIEW, member_channel="web")
            db.add(LegacyTaskId(tenant_id=tenant.id, legacy_namespace="agent", legacy_id=17, task_id=target.id))
        if change in ("revoked", "role"):
            async with async_session_maker() as db, db.begin():
                member = await db.get(TenantUser, world.memberships[0].id)
                if change == "revoked":
                    member.is_active = False
                else:
                    member.role_id = world.roles["viewer"].id
        scope = other.id if change == "foreign" else tenant.id
        actor = alternate if change == "actor" else owner
        with (
            tenant_scope(scope, bypass=change == "bypass"),
            permission_scope(actor, member_grants=workspace_grants("owner")),
        ):
            async with async_session_maker() as db:
                assert await schedule_destinations(db, identity, {17}) == {}


async def test_schedule_numbers_stay_within_the_issued_namespace(personal_world):
    from app.services.notifications.attention import schedule_destinations
    from app.types import ActionType
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    tenant, actor = personal_world.tenants[0], personal_world.users[0]
    with tenant_scope(tenant.id), permission_scope(actor, member_grants=workspace_grants("owner")):
        target = await task_service.create(CreateTask(title="Exact alias"))
        async with async_session_maker() as db:
            identity = await task_service.action_actor(db, ActionType.VIEW, member_channel="web")
            db.add_all(
                LegacyTaskId(tenant_id=tenant.id, legacy_namespace="agent", legacy_id=key, task_id=target.id)
                for key in (13, 2**31)
            )
            await db.flush()
            with observed_schedule_imports() as imports, observed_sql() as statements:
                assert await schedule_destinations(db, identity, {2**31}) == {}
                assert await schedule_destinations(db, identity, {True, 0, -1, "1", 2**64}) == {}
                assert not statements and not imports
            assert await schedule_destinations(db, identity, {13, 2**31}) == {13: f"/web/tasks/{target.id}"}
