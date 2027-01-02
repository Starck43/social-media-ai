"""Local-only test_schema: confirmed canonical event -> periodic worker -> planner."""

import json
from datetime import datetime, timezone

import pytest
from httpx import Response
from sqlalchemy import select

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.integrations.calendar.google import GoogleCalendar
from app.jobs.job_handlers.calendar_sync import handle_calendar_sync
from app.models.calendar import CalendarEvent, SourceObject
from app.models.planner import TaskSourceLink
from app.services.calendar.service import calendar_service
from app.services.calendar.task_events import continuation, destinations, preview_task_event
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.planner.tasks import PlannerConflict
from app.services.workspace.task_surface import calendar_view
from tests.calendar import test_p22_t114_task_events as tasks
from tests.calendar import test_p23_t31_delivery_db as delivery
from tests.calendar.test_p23_t31_delivery_db import TITLE, connection, fields, scope

# Register the existing isolated fixtures, including their real teardown.
calendar_test_schema_gate = tasks.calendar_test_schema_gate
calendar_world = tasks.calendar_world
personal_world = tasks.personal_world
google_calendar_for_members = tasks.google_calendar_for_members
enabled = tasks.enabled
writable = delivery.writable

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _round_trip(world, conn):
    with scope(world):
        await calendar_service.choose(conn)
        task = await task_service.create(
            CreateTask(title=TITLE, due_at=datetime(2027, 2, 3, 7, tzinfo=timezone.utc), timezone="Europe/Moscow")
        )
        token = continuation(world.tenants[0].id, world.users[0].id, task.id, task.version)
        request = fields(task, conn)
        preview = await preview_task_event(calendar_service, request, token)
        assert preview["title"] == task.title
        approved = dict(task_event=request, context=token, confirmation=preview["confirmation"])
        result = await calendar_service.execute(None, **approved)
        assert result["state"] == "succeeded"
        with pytest.raises(PlannerConflict, match="already_linked"):
            await calendar_service.execute(None, **approved)
    with tenant_scope(world.tenants[0].id):
        with pytest.raises(ValueError, match="payload_forbidden"):
            await handle_calendar_sync({"connection_id": conn})
        for _ in range(2):
            sync = await handle_calendar_sync({})
            assert sync == {"status": "ok", "runs": [{"state": "synced", "events": 1}]}
    with scope(world):
        assert await destinations(task.id, task.version, token) == {"linked": "synced"}
        async with async_session_maker() as session:
            records = await session.execute(
                select(CalendarEvent.id, TaskSourceLink.task_id, CalendarEvent.state)
                .join(SourceObject, SourceObject.id == CalendarEvent.source_object_id)
                .outerjoin(TaskSourceLink, TaskSourceLink.source_object_id == SourceObject.id)
                .where(SourceObject.connection_id == conn, SourceObject.tenant_id == world.tenants[0].id)
            )
            assert records.all() == [(result["event_id"], task.id, "synced")]
        month = await calendar_view(year=2027, month=2, timezone_name="Europe/Moscow")
        events = next(row for row in month["providers"] if row["kind"] == "event")
        assert events["status"] == "available" and events["range_complete"]
        assert [(item["title"], item["date"], item["time"]) for item in events["items"]] == [
            (TITLE, "2027-02-03", "10:00")
        ]
        assert await task_service.get(task.id) == task


async def test_timed_yandex_rest_task(calendar_world, writable, monkeypatch):
    calls = delivery.provider(monkeypatch)
    await _round_trip(calendar_world, writable)
    assert calls.count("POST") == 1


@pytest.mark.usefixtures("google_calendar_for_members", "enabled")
async def test_timed_google_task(calendar_world, monkeypatch):
    conn = await connection(calendar_world)
    writes = []
    cursors = []

    class Remote:
        async def request(self, method, url, *, headers, content=None, params=None):
            assert url.endswith("/calendars/primary/events") and headers["Authorization"] == "Bearer synthetic"
            if method == "POST":
                payload = json.loads(content)
                assert not writes and payload["summary"] == TITLE and payload["id"]
                assert not payload.get("attendees")
                writes.append(dict(payload, etag="first"))
                return Response(200, json=writes[0])
            assert method == "GET" and len(writes) == 1
            if params["singleEvents"] == "false":
                cursors.append(params.get("syncToken"))
                return Response(200, json={"items": writes, "nextSyncToken": f"after-{len(cursors)}"})
            assert params["singleEvents"] == "true" and "syncToken" not in params
            return Response(200, json={"items": writes})

    def factory(row):
        assert row.id == conn and row.provider_id == "google_calendar"
        return GoogleCalendar("synthetic", row.config["calendar_id"], transport=Remote())

    monkeypatch.setattr(calendar_service, "adapter_factory", factory)
    await _round_trip(calendar_world, conn)
    assert cursors == [None, "after-1"] and len(writes) == 1
