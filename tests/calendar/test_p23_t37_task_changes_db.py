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
