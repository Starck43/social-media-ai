"""Authenticated notification settings and bounded receipts on synthetic PostgreSQL."""

from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.main import create_application
from app.models import NotificationPreference, NotificationReceipt
from app.services.notifications.reminders import ReminderNotifications
from app.types import NotificationType
from tests.shared.fixtures.personal_workspace import personal_world
from tests.shared.web_session import session_cookie

pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_center_saves_choices_and_reads_only_submitted_receipts(personal_world):
    world = personal_world
    user, other = world.users[:2]
    tenant = world.tenants[0].id
    app = create_application()

    async def create(recipient):
        with tenant_scope(tenant):
            return await NotificationReceipt.objects.publish(
                recipient_user_ids=[recipient.id],
                title="Result",
                message="Fixture",
                notification_type=NotificationType.REPORT_READY,
            )

    first, second, foreign = await create(user), await create(user), await create(other)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver.invalid") as client:
        client.cookies.set("session", session_cookie(user, tenant), domain="testserver.invalid")
        token = app.state.csrf_manager.generate_token()
        prefs_url = "/notifications/preferences"
        default = (await client.get(prefs_url)).json()["preferences"]
        assert default["categories"]["errors"] == "popup" and default["categories"]["results"] == "center"
        assert await NotificationPreference.objects.get_for_user(user.id) is None
        previous = dict(version=1, tasks=False, connections=False, quiet=False, start="22:00", end="08:00", popup=False)
        await NotificationPreference.objects.save_for_user(user.id, previous)
        assert (await client.get(prefs_url)).json()["preferences"] == previous
        prefs = {**default, "tasks": False, "popup": False, "categories": {**default["categories"], "delivery": "off"}}
        body = {"_csrf": token, "preferences": prefs}
        assert (await client.post(prefs_url, json={**body, "_csrf": "invalid"})).status_code == 403
        assert (await client.post(prefs_url, json=body)).json()["preferences"] == prefs
        assert (await client.get(prefs_url)).json()["preferences"] == prefs
        assert (await client.post(prefs_url, json={**body, "preferences": previous})).status_code == 409
        assert await NotificationPreference.objects.get_for_user(other.id) is None
        async with async_session_maker() as session:
            _, reason = await ReminderNotifications().allowed_at(session, user.id, "UTC", datetime.now(timezone.utc))
            assert reason == "tasks_disabled"
        enabled = {**prefs, "tasks": True}
        assert (await client.post(prefs_url, json={**body, "preferences": enabled})).json()["preferences"] == enabled
        async with async_session_maker() as session:
            assert await ReminderNotifications().allowed_at(session, user.id, "UTC", datetime.now(timezone.utc)) == (
                None,
                None,
            )
        assert (await client.post(prefs_url + "/reset", json={"_csrf": token})).json()["preferences"] == default
        shown = (await client.get("/notifications")).json()["notifications"]
        assert {n["id"] for n in shown if n["kind"] == "notification"} == {first.id, second.id}
        late = await create(user)
        form = {"_csrf": token, "workspace_id": str(tenant)}
        url = "/notifications/read-all"
        assert (await client.post(url, data=form)).status_code == 422
        assert (await client.post(url, data={**form, "ids": [first.id] * 101})).status_code == 422
        assert (await client.post(url, data={**form, "ids": [first.id], "workspace_id": "0"})).status_code == 409
        response = await client.post(url, data={**form, "ids": [first.id, foreign.id]})
        assert response.json()["marked"] == 1
        remaining = (await client.get("/notifications")).json()["notifications"]
        assert {n["id"] for n in remaining if n["kind"] == "notification"} == {second.id, late.id}
