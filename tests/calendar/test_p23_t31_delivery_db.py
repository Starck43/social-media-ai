"""PostgreSQL and HTTP task-to-calendar delivery with synthetic Yandex transport only."""

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

from app.admin.csrf import CSRFTokenManager
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id
from app.integrations.calendar.transport import YANDEX_CALENDAR_API, CalendarTransport
from app.integrations.calendar.yandex_api import CREATE_SCOPE
from app.integrations.oauth.service import decode_secret_bundle, encode_secret_bundle
from app.models import BusinessCommand, BusinessCommandTarget, WorkspaceConnection, WorkspaceConnectionSecret
from app.models.calendar import CalendarEvent, SourceObject
from app.models.planner import TaskSourceLink
from app.services.calendar.contracts import CalendarError, WritePreview
from app.services.calendar.service import CAPABILITY, PENDING_CREATE, calendar_service
from app.services.calendar.task_events import continuation, destinations, preview_task_event
from app.services.commands import ledger
from app.services.commands.ledger import CommandDenied
from app.services.connections import provider_oauth
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.web.task_surface import router
from tests.calendar.test_p16_t03_t04_service_db import (  # noqa: F401
    calendar_test_schema_gate,
    calendar_world,
    connection,
    personal_world,
    scope,
)
from tests.calendar.test_p22_t114_task_events import fields

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

CALENDAR = "019eb15f-5bb9-7a98-b605-e9a81961f7c4"
EVENT = "123e4567-e89b-12d3-a456-426655440000"
CLIENT = "synthetic-calendar-writer"
TITLE = "Тест мероприятия"


def grant(scope=CREATE_SCOPE):
    return encode_secret_bundle(
        access_token="synthetic-access",
        refresh_token=None,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
        client_id=CLIENT,
        scope=scope,
    )


@pytest.fixture
async def writable(calendar_world, monkeypatch):
    monkeypatch.setattr(settings, "CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "YANDEX_CALENDAR_CLIENT_ID", CLIENT)
    monkeypatch.setattr(settings, "YANDEX_CALENDAR_CLIENT_SECRET", "synthetic-secret")
    monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", True)
    monkeypatch.setattr(ledger, "RUNTIME_ENABLED_CAPABILITIES", {CAPABILITY})

    async def unexpected(*args, **kwargs):
        pytest.fail("Unexpected calendar I/O")

    monkeypatch.setattr(CalendarTransport, "request", unexpected)
    conn = await connection(calendar_world, provider="yandex_calendar")
    with scope(calendar_world):
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, conn)
            row.config = {**row.config, "calendar_id": CALENDAR, "calendar_api": "rest"}
            session.add(WorkspaceConnectionSecret(connection_id=conn, secret_encrypted=grant()))
    return conn


async def manual(world, conn):
    task = await task_service.create(CreateTask(title=TITLE, description="private note", due_date=date(2027, 2, 5)))
    context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
    return task, context, fields(task, conn)


def provider(
    monkeypatch,
    *,
    get_status=200,
    can_create=True,
    post_status=201,
    race=None,
    token="synthetic-access",
    during_get=None,
    during_post=None,
):
    calls = []

    async def request(self, method, url, *, headers, content=None, params=None):
        assert headers["Authorization"] == "OAuth " + token
        calls.append(method)
        if url == YANDEX_CALENDAR_API + "/user-calendars/" + CALENDAR:
            assert method == "GET" and content is None
            if during_get:
                during_get()
            return Response(
                get_status, json={"calendar_id": CALENDAR, "capabilities": {"can_create_events": can_create}}
            )
        assert url == YANDEX_CALENDAR_API + "/events"
        body = {
            "summary": TITLE,
            "start": {"date_time": "2027-02-03T10:00:00", "time_zone": "Europe/Moscow"},
            "end": {"date_time": "2027-02-03T11:00:00", "time_zone": "Europe/Moscow"},
        }
        if method == "GET":
            assert params["calendar_ids"] == CALENDAR
            return Response(
                200, json={"items": [{**body, "event_id": EVENT, "calendars": [{"calendar_id": CALENDAR}]}]}
            )
        assert method == "POST" and json.loads(content) == {**body, "calendar_id": CALENDAR}
        # Another transaction must see the committed claim before the first POST.
        async with async_session_maker() as session:
            command = (
                await session.scalars(
                    select(BusinessCommand).where(
                        BusinessCommand.tenant_id == current_tenant_id(),
                        BusinessCommand.state == "claimed",
                        BusinessCommand.capability == CAPABILITY,
                    )
                )
            ).one()
            assert command.approval_policy == "per_item" and command.payload["canonical_task_id"]
            row = await session.get(CalendarEvent, command.payload["event_id"])
            assert row.state == "unknown"
            source = await session.get(SourceObject, row.source_object_id)
            assert source.external_id.startswith(PENDING_CREATE)
            assert (
                await session.scalar(
                    select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == command.id)
                )
            ).state == "claimed"
        if race:
            assert await calendar_service.sync(race) == {"state": "synced", "events": 1}
        if during_post:
            await during_post()
        if post_status is None:
            raise TimeoutError
        return Response(post_status, json={"event_id": EVENT})

    monkeypatch.setattr(CalendarTransport, "request", request)
    return calls


async def test_confirmed_http_create_merges_racing_sync_and_preserves_task(calendar_world, writable, monkeypatch):
    calls = provider(monkeypatch, race=writable)
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("synthetic")
    app.include_router(router, prefix="/web")
    with scope(calendar_world):
        task, context, event = await manual(calendar_world, writable)
        choices = await destinations(task.id, task.version, context)
        assert [item["id"] for item in choices["choices"]] == [writable]
        assert "Synthetic calendar" in choices["choices"][0]["label"]
        data = {
            **event.model_dump(exclude={"task_id"}),
            "context": context,
            "_csrf": app.state.csrf_manager.generate_token(),
        }
        url = f"/web/tasks/{task.id}/event/"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://app.invalid") as client:
            preview = await client.post(url + "preview", data=data)
            assert preview.status_code == 200 and preview.json()["title"] == task.title
            assert CALENDAR in preview.json()["destination"] and "private note" not in preview.text
            data["confirmation"] = preview.json()["confirmation"]
            assert (await client.post(url + "confirm", data=data)).status_code == 422
            data["confirm"] = "yes"
            assert (await client.post(url + "confirm", data={**data, "end": "2027-02-03T12:00"})).status_code == 409
            assert not calls
            confirmed = await client.post(url + "confirm", data=data)
            assert confirmed.status_code == 200 and confirmed.json()["state"] == "succeeded"
            assert (await client.post(url + "confirm", data=data)).status_code == 409
        assert calls == ["GET", "POST", "GET", "GET"]
        assert await calendar_service.sync(writable) == {"state": "synced", "events": 1}
        assert await task_service.get(task.id) == task
        assert await destinations(task.id, task.version, context) == {"linked": "synced"}
        async with async_session_maker() as session:
            source = (await session.scalars(select(SourceObject).where(SourceObject.connection_id == writable))).one()
            assert source.external_id == EVENT
            row = (
                await session.scalars(
                    select(CalendarEvent).where(CalendarEvent.tenant_id == calendar_world.tenants[0].id)
                )
            ).one()
            assert row.source_object_id == source.id and row.id == confirmed.json()["event_id"]
            assert row.proposal_encrypted is None and row.origin == "local" and row.task_id is None
            link = await session.scalar(select(TaskSourceLink).where(TaskSourceLink.source_object_id == source.id))
            assert link.task_id == task.id and link.relation == "calendar_event"
            target = await session.scalar(
                select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == confirmed.json()["command_id"])
            )
            assert target.state == "succeeded" and target.provider_receipt == EVENT


async def test_grant_connection_owner_and_generic_write_guards(calendar_world, writable, monkeypatch):
    with scope(calendar_world, user=1):
        assigned = await task_service.create(CreateTask(title=TITLE, assignee_id=calendar_world.users[0].id))
    with scope(calendar_world):
        task, context, event = await manual(calendar_world, writable)
        assigned_context = continuation(
            calendar_world.tenants[0].id, calendar_world.users[0].id, assigned.id, assigned.version
        )
        with pytest.raises(PermissionError, match="calendar_owner_required"):
            await preview_task_event(calendar_service, fields(assigned, writable), assigned_context)
        foreign = await connection(calendar_world, user=1)
        with pytest.raises(PlannerUnavailable):
            await preview_task_event(calendar_service, fields(task, foreign), context)
        with scope(calendar_world, workspace=1), pytest.raises(PlannerConflict):
            await preview_task_event(calendar_service, event, context)
        with pytest.raises(PermissionError):
            await calendar_service.preview(
                WritePreview(connection_id=writable, task_id=task.id, event=event.event(TITLE)), "generic"
            )
        preview = await preview_task_event(calendar_service, event, context)
        args = dict(task_event=event, context=context, confirmation=preview["confirmation"])
        monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", False)
        with pytest.raises(PermissionError):
            await calendar_service.execute(None, **args)
        monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", True)
        monkeypatch.setattr(settings, "KILL_CALENDAR_EVENT_WRITE", True)
        with pytest.raises(CommandDenied):
            await calendar_service.execute(None, **args)
        monkeypatch.setattr(settings, "KILL_CALENDAR_EVENT_WRITE", False)
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, writable)
            row.config = {**row.config, "write_consent": False}
        with pytest.raises(PermissionError):
            await calendar_service.execute(None, **args)
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, writable)
            row.config = {**row.config, "write_consent": True}
            secret = await session.get(WorkspaceConnectionSecret, writable)
            secret.secret_encrypted = grant(CREATE_SCOPE.rsplit(" ", 1)[0])
        assert await destinations(task.id, task.version, context) == {"choices": []}
        assert await calendar_service.execute(None, **args) == {"state": "reauth"}
        async with async_session_maker() as session:
            assert (await session.get(WorkspaceConnection, writable)).state == "reauth"
            assert (
                await session.scalar(select(BusinessCommand.id).where(BusinessCommand.connection_id == writable))
                is None
            )


@pytest.mark.parametrize("status", [403, 200])
async def test_preflight_refusal_does_not_claim(calendar_world, writable, monkeypatch, status):
    calls = provider(monkeypatch, get_status=status, can_create=False)
    with scope(calendar_world):
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        args = dict(task_event=event, context=context, confirmation=preview["confirmation"])
        if status == 403:
            assert await calendar_service.execute(None, **args) == {"state": "reauth"}
        else:
            with pytest.raises(CalendarError, match="calendar_not_writable"):
                await calendar_service.execute(None, **args)
        assert calls == ["GET"] and await task_service.get(task.id) == task
        async with async_session_maker() as session:
            assert (
                await session.scalar(select(BusinessCommand.id).where(BusinessCommand.connection_id == writable))
                is None
            )
            assert await session.scalar(select(SourceObject.id).where(SourceObject.connection_id == writable)) is None


@pytest.mark.parametrize("status", [None, 429, 403])
async def test_claimed_create_never_replays_unknown_or_refused(calendar_world, writable, monkeypatch, status):
    calls = provider(monkeypatch, post_status=status)
    with scope(calendar_world):
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        args = dict(task_event=event, context=context, confirmation=preview["confirmation"])
        if status == 403:
            result = await calendar_service.execute(None, **args)
            assert result["state"] == "failed" and result["error_code"] == "write_refused"
            assert await destinations(task.id, task.version, context) == {"choices": []}
        else:
            results = await asyncio.gather(
                calendar_service.execute(None, **args), calendar_service.execute(None, **args), return_exceptions=True
            )
            assert sum(isinstance(value, PlannerConflict) for value in results) == 1
            result = next(value for value in results if isinstance(value, dict))
            assert result["state"] == "unknown"
            assert await calendar_service.sync(writable) == {"state": "synced", "events": 1}
            assert await destinations(task.id, task.version, context) == {"linked": "unknown"}
            with pytest.raises(PlannerConflict):
                await calendar_service.execute(None, **args)
        with pytest.raises(PlannerConflict):
            await calendar_service.execute(result["command_id"])
        assert calls.count("POST") == 1 and await task_service.get(task.id) == task
        async with async_session_maker() as session:
            cmd = await session.get(BusinessCommand, result["command_id"])
            assert cmd.state == result["state"]
            target = await session.scalar(
                select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == cmd.id)
            )
            assert target.state == cmd.state and target.provider_receipt is None


async def test_reused_receipt_cannot_steal_another_tasks_event(calendar_world, writable, monkeypatch):
    calls = provider(monkeypatch)
    with scope(calendar_world):
        first, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        confirmed = await calendar_service.execute(
            None, task_event=event, context=context, confirmation=preview["confirmation"]
        )
        assert confirmed["state"] == "succeeded"
        second, second_context, second_event = await manual(calendar_world, writable)
        second_preview = await preview_task_event(calendar_service, second_event, second_context)
        args = dict(task_event=second_event, context=second_context, confirmation=second_preview["confirmation"])
        result = await calendar_service.execute(None, **args)
        assert result["state"] == "unknown" and result["error_code"] == "calendar_receipt_conflict"
        assert await destinations(first.id, first.version, context) == {"linked": "synced"}
        assert await destinations(second.id, second.version, second_context) == {"linked": "unknown"}
        with pytest.raises(PlannerConflict):
            await calendar_service.execute(None, **args)
        assert calls == ["GET", "POST", "GET", "POST"]
        async with async_session_maker() as session:
            target = await session.scalar(
                select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == result["command_id"])
            )
            assert target.state == "unknown" and target.provider_receipt == EVENT


async def expire_grant(conn, monkeypatch):
    async with async_session_maker() as session, session.begin():
        secret = await session.get(WorkspaceConnectionSecret, conn)
        secret.secret_encrypted = encode_secret_bundle(
            access_token="near-expiry",
            refresh_token="one-time-refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            client_id=CLIENT,
            scope=CREATE_SCOPE,
        )
    calls = []

    async def refresh(url, *, data, **kwargs):
        assert url == provider_oauth.SPECS["yandex_calendar"].token_url
        assert data["grant_type"] == "refresh_token" and data["refresh_token"] == "one-time-refresh"
        assert data["client_id"] == CLIENT and not calls
        calls.append("refresh")
        return 200, {
            "access_token": "rotated-access",
            "refresh_token": "rotated-refresh",
            "scope": CREATE_SCOPE,
            "expires_in": 7200,
        }

    monkeypatch.setattr(provider_oauth, "post_oauth_form", refresh)
    return calls


@pytest.mark.parametrize("status", [200, 429, 503])
async def test_rotation_persists_when_capability_check_fails(calendar_world, writable, monkeypatch, status):
    calls = provider(monkeypatch, token="rotated-access", get_status=status, can_create=False)
    with scope(calendar_world):
        refreshes = await expire_grant(writable, monkeypatch)
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        args = dict(task_event=event, context=context, confirmation=preview["confirmation"])
        code = "calendar_not_writable" if status == 200 else "unexpected_calendar_response"
        with pytest.raises(CalendarError, match=code):
            await calendar_service.execute(None, **args)
        async with async_session_maker() as session:
            secret = await session.get(WorkspaceConnectionSecret, writable)
            bundle = decode_secret_bundle(secret.secret_encrypted)
            assert bundle["access_token"] == "rotated-access" and bundle["refresh_token"] == "rotated-refresh"
            assert (await session.get(WorkspaceConnection, writable)).state == "verified"
            assert (
                await session.scalar(select(BusinessCommand.id).where(BusinessCommand.connection_id == writable))
                is None
            )
            assert await session.scalar(select(SourceObject.id).where(SourceObject.connection_id == writable)) is None
            assert await session.scalar(select(TaskSourceLink.id).where(TaskSourceLink.task_id == task.id)) is None
        with pytest.raises(PlannerConflict, match="calendar_stale_preview"):
            await calendar_service.execute(None, **args)
        assert refreshes == ["refresh"] and calls == ["GET"]


@pytest.mark.parametrize("change,status", [("renew", 401), ("disconnect", 403), ("unchanged", 403)])
async def test_late_refusal_only_invalidates_dispatched_grant(calendar_world, writable, monkeypatch, change, status):
    async def change_access():
        if change == "disconnect":
            assert (await calendar_service.disconnect(writable))["state"] == "disabled"
        elif change == "renew":
            async with async_session_maker() as session, session.begin():
                row = await session.get(WorkspaceConnection, writable, with_for_update=True)
                assert row.state == "verified"
                secret = await session.get(WorkspaceConnectionSecret, writable, with_for_update=True)
                assert decode_secret_bundle(secret.secret_encrypted)["access_token"] == "rotated-access"
                secret.secret_encrypted = grant()

    calls = provider(monkeypatch, token="rotated-access", post_status=status, during_post=change_access)
    with scope(calendar_world):
        refreshes = await expire_grant(writable, monkeypatch)
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        result = await calendar_service.execute(
            None, task_event=event, context=context, confirmation=preview["confirmation"]
        )
        assert refreshes == ["refresh"] and calls == ["GET", "POST"]
        assert result["state"] == "failed" and result["error_code"] == "write_refused"
        async with async_session_maker() as session:
            row = await session.get(WorkspaceConnection, writable)
            secret = await session.get(WorkspaceConnectionSecret, writable)
            if change == "disconnect":
                assert not row.is_active and row.state == "disabled" and not secret.secret_encrypted
            elif change == "renew":
                assert row.is_active and row.state == "verified"
                assert decode_secret_bundle(secret.secret_encrypted)["access_token"] == "synthetic-access"
            else:
                assert row.is_active and row.state == "reauth"
                assert decode_secret_bundle(secret.secret_encrypted)["access_token"] == "rotated-access"
            command = await session.get(BusinessCommand, result["command_id"])
            target = await session.scalar(
                select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == command.id)
            )
            assert command.state == target.state == "failed" and target.provider_receipt is None
            assert await session.get(CalendarEvent, result["event_id"]) is None
            assert await session.scalar(select(SourceObject.id).where(SourceObject.connection_id == writable)) is None
            assert await session.scalar(select(TaskSourceLink.id).where(TaskSourceLink.task_id == task.id)) is None


async def test_kill_after_successful_preflight_keeps_rotation_without_claim(calendar_world, writable, monkeypatch):
    def kill_write():
        monkeypatch.setitem(ledger.RUNTIME_KILL_SWITCHES, CAPABILITY, True)

    calls = provider(monkeypatch, token="rotated-access", during_get=kill_write)
    with scope(calendar_world):
        refreshes = await expire_grant(writable, monkeypatch)
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        args = dict(task_event=event, context=context, confirmation=preview["confirmation"])
        with pytest.raises(CommandDenied, match="calendar_capability_disabled"):
            await calendar_service.execute(None, **args)
        assert refreshes == ["refresh"] and calls == ["GET"]
        assert await task_service.get(task.id) == task
        async with async_session_maker() as session:
            secret = await session.get(WorkspaceConnectionSecret, writable)
            bundle = decode_secret_bundle(secret.secret_encrypted)
            assert bundle["access_token"] == "rotated-access" and bundle["refresh_token"] == "rotated-refresh"
            assert (await session.get(WorkspaceConnection, writable)).state == "verified"
            for model in (BusinessCommand, BusinessCommandTarget, CalendarEvent, SourceObject, TaskSourceLink):
                assert (
                    await session.scalar(select(model.id).where(model.tenant_id == current_tenant_id()).limit(1))
                    is None
                )
        monkeypatch.delitem(ledger.RUNTIME_KILL_SWITCHES, CAPABILITY)
        with pytest.raises(PlannerConflict, match="calendar_stale_preview"):
            await calendar_service.execute(None, **args)
        assert refreshes == ["refresh"] and calls == ["GET"]
