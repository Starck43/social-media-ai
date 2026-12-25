"""Signed personal history and native Inbox on isolated storage transitions."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_engine, async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Job, Notification, NotificationDelivery, NotificationReceipt
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.messenger import messenger_service
from app.services.social.brief_delivery_status import inbox_status
from app.services.social.brief_history import _message_token, delivered_window
from app.services.social.brief_schedule import schedule_for_task
from app.services.social.native_morning_brief import admit_due
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_brief_dispatch import publish_dispatch
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import committed_contraction, without_schedules
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope
from tests.social.test_p22_t98_native_brief_db import DUE, LATE, _execute, _save, _slot
from tests.social.test_p22_t98_native_brief_db import case as case
from tests.social.test_p22_t98_native_brief_db import historical_delivery as historical_delivery
from tests.social.test_p22_t98_native_brief_db import isolated_target as isolated_target

__all__ = ["brief_world", "case", "historical_delivery", "isolated_target", "personal_world"]

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _compare(world, event, token, state, *, job_id=None):
    tenant, user = world.tenants[0].id, world.users[0]

    async def inventory():
        async with async_session_maker() as db:
            entries = list(await db.scalars(select(Notification).filter_by(tenant_id=tenant).order_by(Notification.id)))
            assert [entry.id for entry in entries if entry.related_entity_type == event.related_entity_type] == [
                event.id
            ]
            if job_id is not None:
                job = await db.get(Job, job_id)
                assert job.tenant_id == tenant and job.status == "done"
                # The dispatcher also records a generic completion with no recipients.
                (outcome,) = [entry for entry in entries if entry.id != event.id]
                assert outcome.dedup_key == f"job-outcome:{job_id}:attempt:{job.attempts}:True"
                assert outcome.related_entity_type is None
            else:
                assert [entry.id for entry in entries] == [event.id]
            receipts = await db.execute(
                select(NotificationReceipt.notification_id, NotificationReceipt.user_id).where(
                    NotificationReceipt.notification_id.in_([entry.id for entry in entries])
                )
            )
            assert receipts.all() == [(event.id, user.id)]
            assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant)) is None
            return [(entry.id, entry.dedup_key) for entry in entries]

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

    original = await inventory()
    before = await read()
    async with without_schedules(seal=True):
        assert await read() == before
    assert await read() == before
    assert await inventory() == original


async def test_native_saved_due_and_published_window_survive_reversal(case):
    world, row = case
    with tenant_scope(row.tenant_id):
        job = await admit_due(row.id, DUE, now=LATE)
        notification = (await _execute(job))["result"]["notification_id"]
        slot = await _slot(job)
        assert slot.notification_id == notification
        async with async_session_maker() as db:
            event = await db.get(Notification, notification)
    await _compare(world, event, slot.intent_token, "staged", job_id=job)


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


@pytest.mark.parametrize("paused", [True, False])
async def test_retired_signed_schedule_cannot_advertise_a_future_delivery(brief_world, monkeypatch, paused):
    from app.tasks import schedule_storage

    world = brief_world
    tenant, user = world.tenants[0].id, world.users[0].id
    with owner_scope(world):
        task = await configure_schedule(
            tenant, user, local_time="09:00", timezone_name="Europe/Kirov", days=2, now=DUE - timedelta(hours=1)
        )
        assert task.is_active and task.next_run_at == DUE and schedule_for_task(task).user_id == user
        notice = await publish_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=DUE,
        )
        async with async_session_maker() as db:
            event = await db.get(Notification, notice)
        now = datetime.now(timezone.utc)
        current = await configure_schedule(
            tenant, user, local_time="09:00", timezone_name="Europe/Kirov", days=2, now=now
        )
        assert current.id == task.id and current.next_run_at > now
        if paused:
            monkeypatch.setattr(schedule_storage, "PAUSED_DELIVERY_JOBS", frozenset({"social.brief"}))

        reads = []

        def observe(conn, cursor, statement, parameters, context, executemany):
            if "agent_tasks" in statement.lower() and "pg_trigger" not in statement.lower():
                reads.append(statement)

        sql_event.listen(async_engine.sync_engine, "before_cursor_execute", observe)
        try:
            status = await inbox_status(tenant, user)
        finally:
            sql_event.remove(async_engine.sync_engine, "before_cursor_execute", observe)
        assert status.last_at == event.created_at
        assert (status.state, status.next_at, status.saved_at) == ("unavailable", None, None)
        assert not reads


async def test_native_saved_time_is_hidden_while_a_conflicting_name_is_active(case):
    from app.services.social.brief_writer import require_no_legacy_owner
    from tests.shared.maintenance_storage import observed_schedule_imports

    world, row = case
    with owner_scope(world):
        with observed_schedule_imports() as imports:
            original = await inbox_status(row.tenant_id, row.user_id)
            async with async_session_maker() as db:
                await require_no_legacy_owner(db, row.tenant_id, row.user_id)
        assert not imports
        assert (original.state, original.next_at, original.saved_at) == ("staged", None, DUE)
        # A damaged or repurposed namesake still conflicts. Never rely on
        # a valid v1 payload or a particular job type for this fence.
        alias = await create_legacy_schedule(
            name=f"Morning social brief [{row.user_id}]",
            cron_expr="0 9 * * *",
            job_type="collect",
            payload={},
            is_active=True,
        )
        status = await inbox_status(row.tenant_id, row.user_id)
        assert (status.state, status.next_at, status.saved_at) == ("unavailable", None, None)
        async with async_session_maker() as db, db.begin():
            (await db.get(AgentTask, alias.id)).is_active = False
        assert await inbox_status(row.tenant_id, row.user_id) == original


async def test_missing_seal_never_authorizes_a_status_read(case):
    world, row = case
    with owner_scope(world):
        async with without_schedules():
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await inbox_status(row.tenant_id, row.user_id)


@pytest.mark.parametrize("sealed", [False, True])
async def test_parked_aliases_never_authorize_a_native_brief(case, sealed):
    world, row = case
    with owner_scope(world):
        async with without_schedules(seal=sealed):
            with pytest.raises(RuntimeError, match="maintenance guard missing"):
                await admit_due(row.id, DUE, now=LATE)
        async with async_session_maker() as db:
            assert await db.scalar(select(Job.id).filter_by(tenant_id=row.tenant_id)) is None
        assert (await inbox_status(row.tenant_id, row.user_id)).saved_at == DUE


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires a named private contraction clone")
async def test_native_brief_claim_and_receipt_survive_committed_removal(personal_world, monkeypatch):
    world = personal_world
    tenant, user = world.tenants[0].id, world.users[0].id
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    send = AsyncMock(side_effect=AssertionError("Inbox only"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    async with committed_contraction():
        row = await _save(world)
        assert row.next_due_at == DUE
        with tenant_scope(tenant):
            claims = await asyncio.gather(admit_due(row.id, DUE, now=LATE), admit_due(row.id, DUE, now=LATE))
            (job_id,) = [claim for claim in claims if claim is not None]
            result = await _execute(job_id)
            assert result["result"]["status"] == "queued"
            notification = result["result"]["notification_id"]
            slot = await _slot(job_id)
            assert slot.notification_id == notification
            async with async_session_maker() as db, db.begin():
                job = await db.get(Job, job_id)
                assert job.status == "done" and job.agent_task_id is None
                job.status = "pending"  # Replay this settled attempt on the private clone only.
            replay = await _execute(job_id)
            assert replay["result"] == {"status": "skipped", "reason": "native_brief_already_published"}
        with owner_scope(world):
            window = await delivered_window(tenant, user, notification_id=notification)
            assert await delivered_window(tenant, user, token=slot.intent_token) == window
            assert window.origin == ("social_morning_brief_v2", slot.id)

    with owner_scope(world):
        assert await delivered_window(tenant, user, notification_id=notification) == window
        assert await admit_due(row.id, DUE, now=LATE) is None
        async with async_session_maker() as db:
            assert await db.scalar(select(AgentTask.id).filter_by(tenant_id=tenant)) is None
            receipts = await db.scalars(select(NotificationReceipt.user_id).filter_by(notification_id=notification))
            assert receipts.all() == [user]
            assert await db.scalar(select(NotificationDelivery.id).filter_by(tenant_id=tenant)) is None
            assert (await db.scalars(select(Job.id).filter_by(tenant_id=tenant))).all() == [job_id]
            events = await db.scalars(
                select(Notification.id).filter_by(tenant_id=tenant, related_entity_type="social_morning_brief_v2")
            )
            assert events.all() == [notification]
        assert (await inbox_status(tenant, user)).saved_at == DUE + timedelta(days=1)
    send.assert_not_awaited()


@pytest.mark.skipif(not os.environ.get("T101_COMMIT_REHEARSAL"), reason="requires a named private contraction clone")
async def test_committed_removal_preserves_the_issued_v1_history_hold(brief_world, monkeypatch):
    world = brief_world
    tenant, user = world.tenants[0].id, world.users[0].id
    monkeypatch.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
    with owner_scope(world):
        task = await configure_schedule(
            tenant, user, local_time="09:00", timezone_name="Europe/Kirov", days=2, now=DUE - timedelta(hours=1)
        )
        notice = await publish_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=DUE,
        )
        before = await delivered_window(tenant, user, notification_id=notice)
        async with async_session_maker() as db, db.begin():
            await db.delete(await db.get(AgentTask, task.id))
        async with committed_contraction():
            with pytest.raises(PermissionError, match="native_brief_legacy_history_unresolved"):
                await _save(world)
            assert await delivered_window(tenant, user, notification_id=notice) == before
            assert (await inbox_status(tenant, user)).saved_at is None
        assert await delivered_window(tenant, user, notification_id=notice) == before
        async with async_session_maker() as db:
            assert await db.scalar(select(Job.id).filter_by(tenant_id=tenant)) is None
