"""Use the real create claim, task link and provider receipt with synthetic transport."""

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import BusinessCommandTarget
from app.services.calendar.service import calendar_service
from app.services.calendar.task_changes import ChangeRequest, change_target
from app.services.calendar.task_events import preview_task_event
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict
from app.types import ActionType
from tests.calendar.test_p23_t31_delivery_db import (  # noqa: F401
    EVENT,
    calendar_test_schema_gate,
    calendar_world,
    manual,
    personal_world,
    provider,
    scope,
    writable,
)

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_only_an_intact_creation_authorizes_a_change(calendar_world, writable, monkeypatch):
    calls = provider(monkeypatch)
    with scope(calendar_world):
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        result = await calendar_service.execute(
            None, task_event=event, context=context, confirmation=preview["confirmation"]
        )
        assert result["state"] == "succeeded"
        request = ChangeRequest(
            task_id=task.id,
            expected_version=task.version,
            event_id=result["event_id"],
            connection_id=writable,
            change="delete",
        )
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)

            async def resolve(req=request):
                return await change_target(calendar_service, session, identity, req, context)

            conn, row, source, proof, grant = await resolve()
            assert conn.id == writable and proof == result["command_id"] and grant
            assert row.id == request.event_id and source.external_id == EVENT
            with pytest.raises(PlannerConflict):
                await resolve(request.model_copy(update={"event_id": row.id + 1}))
            for state in ["pending", "unknown", "conflict", "deleted"]:
                row.state = state
                await session.flush()
                with pytest.raises(PlannerConflict):
                    await resolve()
            row.state = "synced"
            row.origin = "external"
            await session.flush()
            with pytest.raises(PlannerConflict):
                await resolve()
            row.origin = "local"
            target = await session.scalar(
                select(BusinessCommandTarget).where(BusinessCommandTarget.command_id == result["command_id"])
            )
            for missing in [None, "00000000-0000-0000-0000-000000000000"]:
                target.provider_receipt = missing
                await session.flush()
                with pytest.raises(PlannerConflict, match="calendar_creation_proof"):
                    await resolve()
            target.provider_receipt = EVENT
            await session.flush()
            monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", False)
            with pytest.raises(PermissionError):
                await resolve()
            await session.rollback()
        assert calls == ["GET", "POST"]


@pytest.mark.parametrize(
    "operation,outcome",
    [
        ("update", "confirmed"),
        ("delete", "confirmed"),
        ("delete", "uncertain"),
        ("update", "changed"),
        ("delete", "rejected"),
        ("update", "conflict"),
        ("delete", "revoked"),
        ("update", "disconnect"),
        ("delete", "reauth"),
    ],
)
async def test_confirmed_http_change(calendar_world, writable, monkeypatch, operation, outcome):
    import json

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient, Response

    from app.admin.csrf import CSRFTokenManager
    from app.integrations.calendar.transport import YANDEX_CALENDAR_API, CalendarTransport
    from app.models import BusinessCommand
    from app.models.calendar import CalendarEvent
    from app.web.task_surface import router
    from tests.calendar.test_p23_t31_delivery_db import CALENDAR, TITLE

    app = FastAPI()
    app.state.csrf_manager = CSRFTokenManager("synthetic")
    app.include_router(router, prefix="/web")
    writes = []
    reads = []
    remote = dict(
        event_id=EVENT,
        calendars=[{"calendar_id": CALENDAR}],
        sequence=1,
        relation_type="ORGANIZER",
        organizer="owner@example.invalid",
        ical_uid="synthetic@example.invalid",
        updated_at="2026-09-28T08:00:00Z",
        summary=TITLE,
        description="hidden",
        start={"date_time": "2027-02-03T10:00:00", "time_zone": "Europe/Moscow"},
        end={"date_time": "2027-02-03T11:00:00", "time_zone": "Europe/Moscow"},
    )

    async def exchange(self, method, url, *, headers, content=None, params=None):
        path = url.removeprefix(YANDEX_CALENDAR_API)
        assert headers["Authorization"] == "OAuth synthetic-access"
        if method == "GET":
            reads.append(path)
            # Three discovery reads, three preview reads, three preparation reads.
            if len(reads) == 10:
                if outcome == "revoked":
                    monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", False)
                if outcome == "disconnect":
                    await calendar_service.disconnect(writable)
            return Response(
                200,
                json={
                    "/user-calendars/" + CALENDAR: dict(calendar_id=CALENDAR, capabilities={"can_edit_events": True}),
                    "/events/" + EVENT: remote,
                    "/events/" + EVENT + "/participants": {"items": [], "limit": 10},
                }[path],
            )
        assert path == "/events/" + EVENT
        async with async_session_maker() as session:
            command = (
                await session.scalars(
                    select(BusinessCommand).where(
                        BusinessCommand.tenant_id == calendar_world.tenants[0].id,
                        BusinessCommand.state == "claimed",
                        BusinessCommand.connection_id == writable,
                    )
                )
            ).one()
            assert command.payload["operation"] == operation and command.approval_policy == "per_item"
            assert (await session.get(CalendarEvent, command.payload["event_id"])).state == "unknown"
        writes.append(method)
        if outcome == "uncertain":
            raise TimeoutError
        if outcome == "reauth":
            return Response(401)
        if outcome == "rejected":
            return Response(403)
        if outcome == "conflict":
            return Response(409)
        if method == "DELETE":
            assert content is None
            return Response(204)
        assert json.loads(content) == {"summary": "New title"}
        return Response(200, json={**remote, "summary": "New title", "sequence": 2})

    with scope(calendar_world):
        provider(monkeypatch)
        task, context, event = await manual(calendar_world, writable)
        preview = await preview_task_event(calendar_service, event, context)
        created = await calendar_service.execute(
            None, task_event=event, context=context, confirmation=preview["confirmation"]
        )
        monkeypatch.setattr(CalendarTransport, "request", exchange)
        data = dict(context=context, expected_version=task.version, _csrf=app.state.csrf_manager.generate_token())
        url = f"/web/tasks/{task.id}/event/"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://app.invalid") as client:
            result = await client.post(url + "destinations", data=data)
            assert result.status_code == 200 and result.json()["editable"]["title"] == TITLE
            data.update(change=operation, event_id=created["event_id"], connection_id=writable)
            if operation == "update":
                data.update(
                    title="New title", start="2027-02-03T10:00", end="2027-02-03T11:00", timezone="Europe/Moscow"
                )
            preview = await client.post(url + "preview", data=data)
            assert preview.status_code == 200 and "hidden" not in preview.text and EVENT not in preview.text
            data["confirmation"] = preview.json()["confirmation"]
            assert (await client.post(url + "confirm", data=data)).status_code == 422
            data["confirm"] = "yes"
            assert (
                await client.post(url + "confirm", data={**data, "event_id": created["event_id"] + 1})
            ).status_code == 409
            if outcome == "changed":
                remote["sequence"] = 2
                assert (await client.post(url + "confirm", data=data)).status_code == 409
                assert not writes
                return
            response = await client.post(url + "confirm", data=data)
            if outcome in {"revoked", "disconnect"}:
                assert response.status_code == 200 and response.json()["state"] == "failed"
                assert len(reads) == 12 and not writes
                return
            if outcome == "reauth":
                assert response.json()["error_code"] == "change_reauth"
                assert (await client.post(url + "destinations", data=data)).json()["reauth"] is True
                assert writes == ["DELETE"]
                return
            expected = {"confirmed": "succeeded", "rejected": "failed", "conflict": "failed", "uncertain": "unknown"}[
                outcome
            ]
            assert response.status_code == 200 and response.json()["state"] == expected
            assert (await client.post(url + "confirm", data=data)).status_code == 409
            assert writes == ["DELETE" if operation == "delete" else "PATCH"]
            assert await task_service.get(task.id) == task
            async with async_session_maker() as session:
                row = await session.get(CalendarEvent, created["event_id"])
                assert row.state == (
                    "unknown"
                    if outcome == "uncertain"
                    else "deleted" if outcome == "confirmed" and operation == "delete" else "synced"
                )
                target = await session.scalar(
                    select(BusinessCommandTarget).where(
                        BusinessCommandTarget.command_id == response.json()["command_id"]
                    )
                )
                assert target.state == expected and target.provider_receipt == (
                    EVENT if expected == "succeeded" else None
                )
