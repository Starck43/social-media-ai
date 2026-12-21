"""Signed personal history remains read-only while both old tables are parked."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import AgentTask, Notification, NotificationDelivery
from app.services.notifications.inbox import PersonalInbox
from app.services.social.brief_delivery_status import inbox_status
from app.services.social.brief_history import _message_token, delivered_window
from app.services.social.brief_schedule import configure_schedule, publish_dispatch, schedule_for_task
from app.services.social.native_morning_brief import admit_due
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.maintenance_storage import without_schedules
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_native_brief_db import DUE, LATE, _execute, _slot
from tests.social.test_p22_t98_native_brief_db import case as case
from tests.social.test_p22_t98_native_brief_db import isolated_target as isolated_target

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _compare(world, event, token, state):
    tenant, user = world.tenants[0].id, world.users[0]

    async def read():
        with owner_scope(world):
            window = await delivered_window(tenant, user.id, notification_id=event.id)
            assert await delivered_window(tenant, user.id, token=token) == window
            link = await PersonalInbox(user).destination(event)
            assert "brief_id=" in link and "brief_token" not in link
            status = await inbox_status(tenant, user.id)
            assert status.state == state and status.next_at is None and status.last_at == event.created_at
            if state == "staged":
                assert status.saved_at == DUE + timedelta(days=1)
            else:
                assert status.saved_at is None
        with owner_scope(world, user_index=1):
            with pytest.raises(PermissionError):
                await delivered_window(tenant, world.users[1].id, token=token)
            assert (await inbox_status(tenant, world.users[1].id)).last_at is None
        return window, link, status

    before = await read()
    async with without_schedules(seal=True):
        assert await read() == before
    assert await read() == before
    async with async_session_maker() as db:
        assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant)) is None
        assert (await db.scalars(select(Notification.id).filter_by(tenant_id=tenant))).all() == [event.id]


async def test_native_saved_due_and_published_window_survive_reversal(case):
    world, row = case
    with tenant_scope(row.tenant_id):
        job = await admit_due(row.id, DUE, now=LATE)
        notification = (await _execute(job))["result"]["notification_id"]
        slot = await _slot(job)
        assert slot.notification_id == notification
        async with async_session_maker() as db:
            event = await db.get(Notification, notification)
    await _compare(world, event, slot.intent_token, "staged")


async def test_issued_v1_inbox_window_survives_after_schedule_deletion(brief_world):
    world = brief_world
    tenant, user = world.tenants[0].id, world.users[0].id
    with owner_scope(world):
        task = await configure_schedule(
            tenant, user, local_time="09:00", timezone_name="Europe/Kirov", days=2, now=DUE - timedelta(hours=1)
        )
        notification = await publish_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=task.next_run_at,
        )
    async with async_session_maker() as db, db.begin():
        event = await db.get(Notification, notification)
        await db.delete(await db.get(AgentTask, task.id))
    await _compare(world, event, _message_token(event), "unavailable")


async def test_missing_seal_never_authorizes_a_status_read(case):
    world, row = case
    with owner_scope(world):
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await inbox_status(row.tenant_id, row.user_id)
