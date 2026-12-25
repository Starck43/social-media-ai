"""Open true committed personal receipts on PostgreSQL without any send."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Job, Notification, NotificationDelivery, NotificationReceipt, TenantUser
from app.services.notifications.inbox import PersonalInbox
from app.services.notifications.messenger import messenger_service
from app.services.social.brief_history import _message_token, delivered_window
from app.services.social.brief_schedule import (
    report_window_from_message,
    schedule_for_task,
)
from app.web import digests
from scripts.rehearse_task_fence import _check_target
from tests.shared.fixtures.personal_workspace import personal_world as personal_world
from tests.shared.legacy_brief_dispatch import publish_dispatch
from tests.shared.legacy_brief_signing import prepare_dispatch
from tests.shared.legacy_delivery import configure_schedule
from tests.shared.legacy_schedules import AgentTask
from tests.social.test_p20_t02_schedule_db import brief_world as brief_world
from tests.social.test_p20_t02_schedule_db import owner_scope

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]
UTC = timezone.utc


@pytest.fixture(scope="module", autouse=True)
async def isolated_target():
    if settings.DB_SCHEMA != "t12_drill":
        pytest.skip("private t12_drill required")
    async with async_session_maker() as session:
        await _check_target(session)


@pytest.fixture
async def delivered(brief_world, monkeypatch):
    world = brief_world
    user = world.users[0]
    tenant = world.tenants[0].id
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://brief.example.invalid")
    send = AsyncMock(side_effect=AssertionError("historical opening attempted a transport"))
    monkeypatch.setattr(messenger_service, "send_notification", send)
    with owner_scope(world):
        task = await configure_schedule(
            tenant,
            user.id,
            local_time="09:00",
            timezone_name="Europe/Kirov",
            days=2,
            channel="telegram",
            notify_confirmed=True,
            now=datetime.now(UTC) - timedelta(days=5),
        )
        published = await publish_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=task.next_run_at,
        )
    async with async_session_maker() as session:
        event = await session.get(Notification, published)
        delivery = await session.scalar(select(NotificationDelivery).filter_by(notification_id=event.id))
        assert delivery.state == "pending"
    assert _message_token(event)
    yield world, task, event
    send.assert_not_awaited()


async def test_open_real_inbox_and_issued_url_after_schedule_edit_and_deletion(delivered, monkeypatch):
    world, task, event = delivered
    user = world.users[0]
    tenant = world.tenants[0].id
    token = _message_token(event)
    issued = urlsplit(event.message.rsplit(" ", 1)[-1])
    issued_url = f"{issued.path}?{issued.query}"
    with owner_scope(world):
        original = await delivered_window(tenant, user.id, notification_id=event.id)
        never_published = await prepare_dispatch(
            schedule_for_task(task),
            task_id=task.id,
            task_config_token=task.payload["signed_config"],
            scheduled_for=task.next_run_at + timedelta(days=1),
        )
        with pytest.raises(PermissionError):
            await delivered_window(
                tenant, user.id, token=_message_token(Notification(message=never_published["message"]))
            )
        inbox_url = await PersonalInbox(user).destination(event)
        assert inbox_url and "days=2" in inbox_url and "brief_id=" in inbox_url and "brief_token" not in inbox_url
        edited = await configure_schedule(
            tenant,
            user.id,
            local_time="08:00",
            timezone_name="UTC",
            days=1,
            channel="inbox",
        )
        assert edited.id == task.id and report_window_from_message(event, task=edited, user_id=user.id) is None
        assert await delivered_window(tenant, user.id, token=token) == original
    async with async_session_maker() as session, session.begin():
        await session.delete(await session.get(AgentTask, task.id))
        # Unknown external acceptance does not invalidate an already committed
        # in-app receipt, and observing the receipt never retries or settles it.
        delivery = await session.scalar(select(NotificationDelivery).filter_by(notification_id=event.id))
        delivery.state = "unknown"

    app = FastAPI()
    app.include_router(digests.router)

    @app.middleware("http")
    async def test_scope(request: Request, call_next):
        request.state.tenant_id = tenant
        request.state.web_user = user
        request.scope["session"] = {}
        with owner_scope(world):
            return await call_next(request)

    def render_observed_window(request, template, *, brief, **extra):
        return JSONResponse(dict(start=brief.start.isoformat(), end=brief.end.isoformat(), zone=brief.timezone))

    monkeypatch.setattr(digests, "render", render_observed_window)
    monkeypatch.setattr(digests, "perms_can", lambda *_: False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        for link in (issued_url, inbox_url):
            response = await client.get(link)
            assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
            assert response.json() == {
                "start": original.start.isoformat(),
                "end": original.end.isoformat(),
                "zone": "Europe/Kirov",
            }
        for link in (
            issued_url + "&start=2020-01-01",
            issued_url + "&brief_token=other",
            inbox_url + "&brief_token=bad",
        ):
            assert (await client.get(link)).status_code == 403
        assert (await client.get("/digests/morning?brief_token=invalid")).status_code == 403
        assert (await client.get("/digests/morning?brief_id=2147483648")).status_code == 403

    async with async_session_maker() as session:
        assert await session.get(AgentTask, task.id) is None
        assert await session.scalar(select(Job.id).filter_by(tenant_id=tenant, job_type="social.brief")) is None
        same_event = await session.get(Notification, event.id)
        assert same_event.message == event.message and same_event.dedup_key == event.dedup_key
        delivery = await session.scalar(select(NotificationDelivery).filter_by(notification_id=event.id))
        assert delivery.state == "unknown"


@pytest.mark.parametrize("change", ["receipt", "expired", "dismissed", "member", "origin"])
async def test_historical_link_refuses_missing_or_revoked_evidence(delivered, change):
    world, task, event = delivered
    user = world.users[0]
    tenant = world.tenants[0].id
    with owner_scope(world, user_index=1), pytest.raises(PermissionError):
        await delivered_window(tenant, world.users[1].id, token=_message_token(event))
    with owner_scope(world), tenant_scope(world.tenants[1].id), pytest.raises(PermissionError):
        await delivered_window(world.tenants[1].id, user.id, token=_message_token(event))
    async with async_session_maker() as session, session.begin():
        receipt = await session.scalar(select(NotificationReceipt).filter_by(notification_id=event.id, user_id=user.id))
        if change == "receipt":
            await session.delete(receipt)
        elif change == "expired":
            (await session.get(Notification, event.id)).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "dismissed":
            receipt.dismissed_at = datetime.now(UTC)
        elif change == "member":
            member = await session.scalar(
                select(TenantUser).filter_by(tenant_id=tenant, user_id=user.id, channel="web")
            )
            member.is_active = False
        else:
            (await session.get(Notification, event.id)).related_entity_id = task.id + 1
    with owner_scope(world):
        with pytest.raises(PermissionError):
            await delivered_window(tenant, user.id, token=_message_token(event))
        assert await PersonalInbox(user).destination(event) is None


async def test_saved_inbox_status_is_personal_and_not_external_delivery(delivered):
    from app.services.social.brief_delivery_status import inbox_status

    world, _, event = delivered
    tenant, user = world.tenants[0].id, world.users[0].id
    with owner_scope(world):
        # The previously committed personal Inbox event is real; external delivery
        # is still pending, so no external next/success is offered by this reader.
        status = await inbox_status(tenant, user)
        assert status.next_at is None and status.last_at == event.created_at
        task = await configure_schedule(tenant, user, local_time="08:00", timezone_name="UTC", channel="inbox")
        status = await inbox_status(tenant, user)
        # Even a signed future occurrence cannot run after v1 publication retirement.
        assert task.is_active and task.next_run_at is not None and schedule_for_task(task).user_id == user
        assert (status.state, status.next_at, status.saved_at) == ("unavailable", None, None)
        assert status.last_at == event.created_at
    with owner_scope(world, user_index=1):
        other = await inbox_status(tenant, world.users[1].id)
        assert other.next_at is None and other.last_at is None
        with pytest.raises(PermissionError):
            await inbox_status(tenant, user)
    async with async_session_maker() as session:
        delivery = await session.scalar(select(NotificationDelivery).filter_by(notification_id=event.id))
        assert delivery.state == "pending"
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=tenant)))


async def test_dormant_native_inbox_due_is_saved_but_not_announced_as_live(brief_world, monkeypatch):
    from app.services.social.brief_delivery_status import inbox_status
    from app.services.social.native_morning_brief import save_settings

    world = brief_world
    tenant, user = world.tenants[0].id, world.users[0].id
    with owner_scope(world):
        with monkeypatch.context() as opt_in:
            opt_in.setattr(settings, "NATIVE_MORNING_BRIEF_ENABLED", True)
            await save_settings(
                user_id=user,
                enabled=True,
                local_time="09:00",
                timezone_name="Europe/Kirov",
                days=1,
                inbox_consent=True,
                expected_revision=0,
                now=datetime(2026, 12, 13, 7, tzinfo=UTC),
            )
        status = await inbox_status(tenant, user)
        assert status.state == "staged" and status.next_at is None and status.last_at is None
        assert status.saved_at == datetime(2026, 12, 14, 6, tzinfo=UTC)
    with owner_scope(world, user_index=1):
        denied = await inbox_status(tenant, world.users[1].id)
        assert denied.next_at is None and denied.saved_at is None and denied.last_at is None
    async with async_session_maker() as session:
        assert not list(await session.scalars(select(Job).filter_by(tenant_id=tenant)))
