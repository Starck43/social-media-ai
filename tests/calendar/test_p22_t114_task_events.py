"""Canonical task writes on isolated PostgreSQL with only the external adapter replaced."""

import asyncio
from datetime import date
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.core.database import async_session_maker
from app.integrations.calendar.caldav import YandexCalendar
from app.integrations.calendar.google import GoogleCalendar
from app.integrations.oauth.service import OAuthFlowError
from app.models import BusinessCommand, WorkspaceConnection
from app.models.calendar import CalendarChoice, CalendarEvent
from app.models.planner import PlannerTask, Task, TaskPlanRevision, TaskSourceLink
from app.services.calendar.contracts import WritePreview
from app.services.calendar.service import CAPABILITY, CalendarService, calendar_service
from app.services.calendar.task_events import TaskEvent, continuation, destinations, preview_task_event
from app.services.commands import ledger
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.web.task_surface import router
from tests.calendar.test_p16_t03_t04_service_db import (  # noqa: F401
    RefreshOAuth,
    calendar_test_schema_gate,
    calendar_world,
    connection,
    google_calendar_for_members,
    personal_world,
    scope,
)

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio, pytest.mark.usefixtures("google_calendar_for_members")]


class CalendarSink:
    def __init__(self, *, timeout=False):
        self.calls = []
        self.timeout = timeout

    async def write(self, external_id, event, etag):
        assert etag is None and external_id and event.title == "Тест мероприятия"
        assert not event.recurrence and not event.description and not event.location
        assert event.start.isoformat() == "2027-02-03T10:00:00+03:00"
        assert event.end.isoformat() == "2027-02-03T11:00:00+03:00"
        self.calls.append(external_id)
        if self.timeout:
            raise TimeoutError
        return {"external_id": external_id, "etag": "v1", "deleted": False, "payload": {}}


def fields(task, conn):
    return TaskEvent(
        task_id=task.id,
        expected_version=task.version,
        connection_id=conn,
        start="2027-02-03T10:00",
        end="2027-02-03T11:00",
        timezone="Europe/Moscow",
    )


@pytest.fixture
def enabled(monkeypatch):
    # Test-local registry entry. Production settings and kill switches stay untouched.
    monkeypatch.setattr(ledger, "RUNTIME_ENABLED_CAPABILITIES", {CAPABILITY})


@pytest.mark.parametrize("provider", ["google_calendar", "yandex_calendar"])
async def test_canonical_collision_preserves_local_and_default(calendar_world, enabled, provider):
    world = calendar_world
    conn = await connection(world, provider=provider)
    other = await connection(world)
    sink = CalendarSink()
    service = CalendarService(adapter_factory=lambda _: sink)
    with scope(world):
        await service.choose(other)
        task = await task_service.create(
            CreateTask(title="Тест мероприятия", description="private note", due_date=date(2027, 2, 5))
        )
        async with async_session_maker() as session, session.begin():
            # Deliberately collide IDs without invoking the planner compatibility writer.
            session.add(
                PlannerTask(
                    id=task.id,
                    owner_user_id=world.users[0].id,
                    tenant_id=world.tenants[0].id,
                    title_encrypted="unrelated",
                    timezone="UTC",
                    priority="medium",
                    status="todo",
                    occurrence_key="once",
                    series_template_encrypted="{}",
                )
            )
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(service, request, context)
        assert preview["title"] == task.title and "private note" not in str(preview)
        assert not sink.calls
        async with async_session_maker() as session:
            assert (
                await session.scalar(select(CalendarEvent.id).where(CalendarEvent.tenant_id == world.tenants[0].id))
                is None
            )
        result = await service.execute(None, task_event=request, context=context, confirmation=preview["confirmation"])
        assert result["state"] == "succeeded"
        assert len(sink.calls) == 1
        assert sink.calls[0].endswith(".ics") == (provider == "yandex_calendar")
        assert await task_service.get(task.id) == task
        assert await destinations(task.id, task.version, context) == {"linked": "synced"}
        async with async_session_maker() as session:
            row = await session.get(CalendarEvent, result["event_id"])
            assert row.task_id is None and row.proposal_encrypted is None and row.state == "synced"
            link = await session.scalar(
                select(TaskSourceLink).where(TaskSourceLink.source_object_id == row.source_object_id)
            )
            assert link.task_id == task.id and link.relation == "calendar_event"
            assert (await session.get(PlannerTask, task.id)).recurrence_source == "planner"
            assert (
                await session.scalar(
                    select(CalendarChoice.connection_id).where(
                        CalendarChoice.tenant_id == world.tenants[0].id,
                        CalendarChoice.owner_user_id == world.users[0].id,
                    )
                )
                == other
            )
        with pytest.raises(PlannerConflict, match="already_linked"):
            await preview_task_event(service, fields(task, other), context)
        await service.choose(conn)
        with pytest.raises(PlannerConflict, match="task_binding"):
            await service.preview(
                WritePreview(connection_id=conn, event_id=row.id, event=request.event("other")),
                "forbidden-legacy-update",
            )
        assert len(sink.calls) == 1


async def test_denial_and_stale_execution_before_io(calendar_world, enabled):
    world = calendar_world
    conn = await connection(world)
    readonly = await connection(world, read_only=True)
    foreign = await connection(world, user=1)
    sink = CalendarSink()
    service = CalendarService(adapter_factory=lambda _: sink)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        choices = await destinations(task.id, task.version, context)
        assert [item["id"] for item in choices["choices"]] == [conn]
        with pytest.raises(PermissionError):
            await preview_task_event(service, fields(task, readonly), context)
        with pytest.raises(PlannerUnavailable):
            await preview_task_event(service, fields(task, foreign), context)
        preview = await preview_task_event(service, request, context)
        kwargs = dict(context=context, confirmation=preview["confirmation"])
        with pytest.raises(PlannerConflict):
            await service.execute(None, task_event=request.model_copy(update={"end": "2027-02-03T12:00"}), **kwargs)
        with scope(world, user=1), pytest.raises(PlannerConflict):
            await service.execute(None, task_event=request, **kwargs)
        with scope(world, workspace=1), pytest.raises(PlannerConflict):
            await destinations(task.id, task.version, context)
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, conn)
            row.config = {**row.config, "write_consent": False}
        with pytest.raises(PermissionError):
            await service.execute(None, task_event=request, **kwargs)
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, conn)
            row.config = {**row.config, "write_consent": True, "calendar_id": "another"}
        with pytest.raises(PlannerConflict, match="stale_preview"):
            await service.execute(None, task_event=request, **kwargs)
        await task_service.update(task.id, UpdateTask(expected_version=1, scope="occurrence", title="Новый заголовок"))
        with pytest.raises(PlannerConflict, match="stale_task"):
            await service.execute(None, task_event=request, **kwargs)
        assert not sink.calls


async def test_task_access_revoked_before_confirmation(calendar_world, enabled):
    world = calendar_world
    conn = await connection(world)
    sink = CalendarSink()
    service = CalendarService(adapter_factory=lambda _: sink)
    with scope(world, user=1):
        task = await task_service.create(CreateTask(title="Тест мероприятия", assignee_id=world.users[0].id))
    with scope(world):
        request = fields(task, conn)
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        preview = await preview_task_event(service, request, context)
    with scope(world, user=1):
        await task_service.update(
            task.id, UpdateTask(expected_version=task.version, scope="occurrence", assignee_id=None)
        )
    with scope(world), pytest.raises(PlannerUnavailable):
        await service.execute(None, task_event=request, context=context, confirmation=preview["confirmation"])
    assert not sink.calls


async def test_unknown_is_durable_and_never_retried(calendar_world, enabled):
    world = calendar_world
    conn = await connection(world)
    sink = CalendarSink(timeout=True)
    service = CalendarService(adapter_factory=lambda _: sink)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        request = fields(task, conn)
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        preview = await preview_task_event(service, request, context)
        kwargs = dict(task_event=request, context=context, confirmation=preview["confirmation"])
        responses = await asyncio.gather(
            service.execute(None, **kwargs), service.execute(None, **kwargs), return_exceptions=True
        )
        assert sum(isinstance(item, PlannerConflict) for item in responses) == 1
        result = next(item for item in responses if isinstance(item, dict))
        assert result["state"] == "unknown"
        with pytest.raises(PlannerConflict):
            await service.execute(None, **kwargs)
        with pytest.raises(PlannerConflict):
            await service.execute(result["command_id"])
        assert len(sink.calls) == 1 and await task_service.get(task.id) == task
        assert await destinations(task.id, task.version, context) == {"linked": "unknown"}
        async with async_session_maker() as session:
            assert (await session.get(BusinessCommand, result["command_id"])).state == "unknown"


async def test_local_save_and_explicit_http_confirmation(calendar_world, enabled, monkeypatch):
    world = calendar_world
    conn = await connection(world)
    sink = CalendarSink()
    monkeypatch.setattr(calendar_service, "adapter_factory", lambda _: sink)
    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("synthetic")
    app.add_middleware(SessionMiddleware, secret_key="synthetic")
    app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parents[2] / "app/static"), name="static")
    app.include_router(router, prefix="/web")

    @app.middleware("http")
    async def tenant(request, call_next):
        request.state.tenant_id = world.tenants[0].id
        request.state.tenant = world.tenants[0]
        request.state.web_user = world.users[0]
        return await call_next(request)

    with scope(world):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://app.invalid") as client:
            local = {"_csrf": app.state.csrf_manager.generate_token(), "title": "Встреча", "due_date": "2027-02-05"}
            saved = await client.post("/web/tasks/new", data=local)
            assert saved.status_code == 303 and "plan_event" not in saved.headers["location"]
            created = await client.post(
                "/web/tasks/new?embedded=1", data={**local, "title": "Тест мероприятия", "plan_event": "yes"}
            )
            assert created.status_code == 303 and "plan_event=1" in created.headers["location"]
            page = await client.get(created.headers["location"])
            assert page.status_code == 200
            form = BeautifulSoup(page.text, "html.parser").select_one("form[data-event-form]")
            data = {item["name"]: item["value"] for item in form.select('input[type="hidden"]')}
            data.update(connection_id=conn, start="2027-02-03T10:00", end="2027-02-03T11:00", timezone="Europe/Moscow")
            assert (await client.post(form["action"], data={**data, "_csrf": ""})).status_code == 403
            preview = await client.post(form["action"], data=data)
            assert preview.status_code == 200 and not sink.calls
            data["confirmation"] = preview.json()["confirmation"]
            url = form["action"].replace("preview", "confirm")
            assert (await client.post(url, data=data)).status_code == 422
            assert not sink.calls
            result = await client.post(url, data={**data, "confirm": "yes"})
            assert result.json()["state"] == "succeeded" and len(sink.calls) == 1
            async with async_session_maker() as session:
                rows = list(await session.scalars(select(Task).where(Task.tenant_id == world.tenants[0].id)))
                assert len(rows) == 2 and all(row.due_date == date(2027, 2, 5) for row in rows)
            placeholder = await client.post(
                "/web/tasks/new?embedded=1", data={**local, "title": "Новая задача", "plan_event": "yes"}
            )
            assert placeholder.status_code == 303 and "plan_event=1" in placeholder.headers["location"]
            for location, expanded in (
                (placeholder.headers["location"], True),
                (placeholder.headers["location"].split("?")[0], False),
            ):
                view = await client.get(location)
                assert view.status_code == 200
                panels = BeautifulSoup(view.text, "html.parser").select("[data-task-event]")
                assert len(panels) == 1 and panels[0].has_attr("open") == expanded
                assert not panels[0].find_parent(attrs={"hidden": True})
                assert not panels[0].find_parent("form")


async def test_google_revocation_keeps_task_and_requires_fresh_preview(calendar_world, enabled):
    world = calendar_world
    conn = await connection(world)
    oauth = RefreshOAuth(OAuthFlowError("oauth_reauth_required"))
    service = CalendarService(oauth=oauth)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(service, request, context)
        kwargs = dict(task_event=request, context=context, confirmation=preview["confirmation"])
        assert await service.execute(None, **kwargs) == {"state": "reauth"}
        assert len(oauth.calls) == 1 and oauth.calls[0]["connection_id"] == conn
        assert await task_service.get(task.id) == task
        assert await destinations(task.id, task.version, context) == {"choices": []}
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, conn)
            assert row.state == "reauth"
            row.state = "verified"
        sink = CalendarSink()
        renewed = CalendarService(adapter_factory=lambda _: sink)
        with pytest.raises(PlannerConflict, match="stale_preview"):
            await renewed.execute(None, **kwargs)
        assert not sink.calls
        kwargs["confirmation"] = (await preview_task_event(renewed, request, context))["confirmation"]
        assert (await renewed.execute(None, **kwargs))["state"] == "succeeded"
        assert len(sink.calls) == 1


async def test_new_plan_blocks_existing_preview(calendar_world, enabled):
    world = calendar_world
    conn = await connection(world)
    sink = CalendarSink()
    service = CalendarService(adapter_factory=lambda _: sink)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(service, request, context)
        async with async_session_maker() as session, session.begin():
            session.add(
                TaskPlanRevision(tenant_id=world.tenants[0].id, task_id=task.id, revision=1, definition_encrypted="{}")
            )
        with pytest.raises(PlannerConflict, match="manual_task_required"):
            await service.execute(None, task_event=request, context=context, confirmation=preview["confirmation"])
        assert not sink.calls


@pytest.mark.parametrize("provider,status", [("google_calendar", 401), ("yandex_calendar", 403)])
async def test_definitive_write_refusal_requires_new_preview(calendar_world, enabled, provider, status):
    world = calendar_world
    conn = await connection(world, provider=provider)
    methods = []

    class Refusal:
        async def request(self, method, url, **kwargs):
            methods.append(method)
            assert method == ("PUT" if provider == "yandex_calendar" else "POST")
            assert kwargs["content"]
            return Response(status)

    transport = Refusal()
    adapter = (
        YandexCalendar("actor", "synthetic", "/calendars/alice/work/", transport=transport)
        if provider == "yandex_calendar"
        else GoogleCalendar("synthetic", "primary", transport=transport)
    )
    service = CalendarService(adapter_factory=lambda _: adapter)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(service, request, context)
        kwargs = dict(task_event=request, context=context, confirmation=preview["confirmation"])
        result = await service.execute(None, **kwargs)
        assert result["state"] == "failed" and result["error_code"] == "write_refused"
        assert await task_service.get(task.id) == task and len(methods) == 1
        assert await destinations(task.id, task.version, context) == {"choices": []}
        async with async_session_maker() as session, session.begin():
            assert (await session.get(BusinessCommand, result["command_id"])).state == "failed"
            row = await session.get(WorkspaceConnection, conn)
            assert row.state == "reauth"
            row.state = "verified"
        sink = CalendarSink()
        renewed = CalendarService(adapter_factory=lambda _: sink)
        with pytest.raises(PlannerConflict):
            await renewed.execute(result["command_id"])
        with pytest.raises(PlannerConflict, match="stale_preview"):
            await renewed.execute(None, **kwargs)
        assert not sink.calls
        kwargs["confirmation"] = (await preview_task_event(renewed, request, context))["confirmation"]
        assert (await renewed.execute(None, **kwargs))["state"] == "succeeded"
        assert len(sink.calls) == 1
        assert await destinations(task.id, task.version, context) == {"linked": "synced"}


@pytest.mark.parametrize("receipt", [401, 412, "timeout"])
async def test_caldav_read_failure_after_put_never_retries(calendar_world, enabled, receipt):
    world = calendar_world
    conn = await connection(world, provider="yandex_calendar")
    methods = []

    class Unconfirmed:
        async def request(self, method, url, **kwargs):
            methods.append(method)
            if method == "PUT":
                assert kwargs["headers"]["If-None-Match"] == "*"
                return Response(201)
            assert method == "GET"
            if receipt == "timeout":
                raise TimeoutError
            return Response(receipt)

    adapter = YandexCalendar("actor", "synthetic", "/calendars/alice/work/", transport=Unconfirmed())
    service = CalendarService(adapter_factory=lambda _: adapter)
    with scope(world):
        task = await task_service.create(CreateTask(title="Тест мероприятия"))
        context = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(service, request, context)
        kwargs = dict(task_event=request, context=context, confirmation=preview["confirmation"])
        result = await service.execute(None, **kwargs)
        assert result["state"] == "unknown"
        assert await destinations(task.id, task.version, context) == {"linked": "unknown"}
        with pytest.raises(PlannerConflict):
            await service.execute(None, **kwargs)
        with pytest.raises(PlannerConflict):
            await preview_task_event(service, request, context)
        assert methods == ["PUT", "GET"]
