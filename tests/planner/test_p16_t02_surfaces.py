"""P16-T02 API and scheduled-job boundary checks; no DB/provider calls."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.services.planner.reminder_contracts import ReminderOut

__source_only__ = True


def reminder(**changes):
    values = {
        "id": 9,
        "tenant_id": 7,
        "task_id": 3,
        "recipient_user_id": 5,
        "channel": "inbox",
        "preset": "day",
        "remind_at": datetime(2026, 11, 10, tzinfo=timezone.utc),
        "snoozed_until": None,
        "next_attempt_at": datetime(2026, 11, 10, tzinfo=timezone.utc),
        "state": "pending",
        "sent_at": None,
        "version": 1,
        "generation": 0,
        "notification_id": None,
        "last_error": None,
        "late": False,
    }
    values.update(changes)
    return ReminderOut(**values)


async def test_api_reminder_routes_are_typed_and_delegate_to_service(monkeypatch):
    from app.api.v1.conventions import validate_business_routes
    from app.api.v1.endpoints import planner as api

    validate_business_routes(api.router)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    for route in api.router.routes:
        for dependency in route.dependant.dependencies:
            app.dependency_overrides[dependency.call] = lambda: None
    expected = reminder()
    monkeypatch.setattr(api.reminder_service, "list", AsyncMock(return_value=[expected]))
    monkeypatch.setattr(api.reminder_service, "create", AsyncMock(return_value=expected))
    monkeypatch.setattr(api.reminder_service, "snooze", AsyncMock(return_value=expected))
    monkeypatch.setattr(api.reminder_service, "reschedule", AsyncMock(return_value=expected))
    monkeypatch.setattr(api.reminder_service, "cancel", AsyncMock(return_value=expected))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://unit.invalid") as client:
        assert (await client.get("/api/v1/planner/tasks/3/reminders")).json()[0]["task_id"] == 3
        created = await client.post("/api/v1/planner/tasks/3/reminders", json={"preset": "day", "channel": "inbox"})
        assert created.status_code == 201 and created.json()["id"] == 9
        assert (
            await client.post("/api/v1/planner/reminders/9/snooze", json={"expected_version": 1, "preset": "week"})
        ).status_code == 200
        assert (
            await client.post(
                "/api/v1/planner/reminders/9/reschedule",
                json={"expected_version": 1, "remind_at": "2026-11-12T09:00:00+03:00"},
            )
        ).status_code == 200
        assert (
            await client.post("/api/v1/planner/reminders/9/cancel", json={"expected_version": 1})
        ).status_code == 200
        invalid = await client.post("/api/v1/planner/tasks/3/reminders", json={"preset": "custom"})
        assert invalid.status_code == 422
    api.reminder_service.create.assert_awaited_once()
    api.reminder_service.snooze.assert_awaited_once_with(9, api.ReminderSnooze(expected_version=1, preset="week"))


async def test_scheduled_handler_runs_due_then_pending_channel_delivery(monkeypatch):
    from app.jobs.job_handlers import planner_reminders

    monkeypatch.setattr(planner_reminders.reminder_service, "dispatch_due", AsyncMock(return_value={"sent": 1}))
    monkeypatch.setattr(
        planner_reminders,
        "escalate_commitments",
        AsyncMock(return_value={"scheduled": 1, "already_escalated": 0}),
    )
    monkeypatch.setattr(
        planner_reminders.reminder_notifications,
        "dispatch_pending",
        AsyncMock(return_value={"sent": 1, "blocked": 0, "unknown": 0, "deferred": 0}),
    )
    result = await planner_reminders.handle_planner_reminders({"limit": 7})
    assert result == {
        "reminders": {"sent": 1},
        "escalations": {"scheduled": 1, "already_escalated": 0},
        "deliveries": {"sent": 1, "blocked": 0, "unknown": 0, "deferred": 0},
    }
    assert planner_reminders.reminder_service.dispatch_due.await_args.kwargs == {"limit": 7}
    assert planner_reminders.escalate_commitments.await_args.kwargs == {"limit": 7}
    assert planner_reminders.reminder_notifications.dispatch_pending.await_args.kwargs == {"limit": 7}
    with pytest.raises(ValueError):
        await planner_reminders.handle_planner_reminders({"limit": True})


def test_dispatch_job_is_bootstrapped_each_minute():
    from app.tasks.bootstrap import DEFAULT_TASKS

    assert DEFAULT_TASKS["planner-reminders-dispatch"] == ("* * * * *", "planner.reminders.dispatch", {})
