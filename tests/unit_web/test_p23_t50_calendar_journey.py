"""Selected calendar -> real provider adapter -> task grid, without a DB or a provider."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright

from app.integrations.calendar.google import GoogleCalendar
from app.services.calendar.service import CalendarService
from app.services.workspace import task_surface as surface
from app.web.deps import templates
from tests.calendar.test_p23_t34_yandex_rest import CALENDAR, MEETING, SELECTED, adapter
from tests.unit_web.test_p20_t10_task_surface import FakeSession

__source_only__ = True
SCRIPT = Path(__file__).resolve().parents[2] / "app/static/js/task-calendar.js"


def _transport(provider):
    expired = httpx.Response(401, json={"error": "not for display"})
    if provider == "yandex_calendar":
        return adapter(SELECTED, {"items": [MEETING]}, expired, SELECTED, {"items": []})
    # Same instant as the Yandex fixture, different provider representation.
    meeting = {"id": "synthetic", "summary": MEETING["summary"], "start": {"dateTime": "2026-03-04T07:00:00Z"}}
    network = AsyncMock()
    network.request.side_effect = [
        httpx.Response(200, json={"items": [meeting]}),
        expired,
        httpx.Response(200, json={"items": []}),
    ]
    return GoogleCalendar("synthetic", "team@example.invalid", transport=network), network.request


def _page(monkeypatch, provider):
    remote, request = _transport(provider)
    conn = SimpleNamespace(
        id=73,
        is_active=True,
        state="verified",
        provider_id=provider,
        auth_method="oauth2",
        config={"calendar_api": "rest"} if provider == "yandex_calendar" else {},
    )
    # Stand in only for the DB and unrelated planner rows: the real range method
    # looks up the actor's selected connection; it must not fall back to another.
    session = FakeSession()
    session.scalar = AsyncMock(return_value=SimpleNamespace(connection_id=conn.id))
    service = CalendarService(adapter_factory=lambda row: remote)
    selected = AsyncMock(return_value=conn)
    monkeypatch.setattr(service, "_connection", selected)
    monkeypatch.setattr(surface, "calendar_service", service)
    monkeypatch.setattr(surface, "async_session_maker", lambda: session)
    monkeypatch.setattr(surface, "has_permission", lambda *_: True)
    monkeypatch.setattr(surface, "get_current_user", object)
    monkeypatch.setattr(surface.planner_service, "_actor", AsyncMock(return_value=(11, 17, "owner")))
    monkeypatch.setattr(surface.planner_service, "calendar_range", AsyncMock(side_effect=PermissionError))
    env = templates.env.overlay(
        loader=ChoiceLoader([DictLoader({"web/base.html": "{% block content %}{% endblock %}"}), templates.env.loader])
    )
    template = env.get_template("web/task_calendar.html")

    def render(status):
        view = asyncio.run(surface.calendar_view(year=2026, month=3, timezone_name="America/Los_Angeles"))
        source = next(source for source in view["providers"] if source["kind"] == "event")
        assert source["status"] == status
        selected.assert_awaited_with(session, 73, (11, 17, "owner"), verified=False)
        return template.render(**view)

    populated = render("available")
    denied = render("reauth")
    assert conn.state == "reauth"
    calls = request.await_count
    assert render("reauth") == denied and request.await_count == calls
    # A successful renewal of *this* connection, not an implicit account switch.
    conn.state = "verified"
    empty = render("available")
    assert request.await_count == (5 if provider == "yandex_calendar" else 3)
    for call in request.await_args_list:
        method, target = call.args
        assert method == "GET"
        if provider == "google_calendar":
            assert target.endswith("/team%40example.invalid/events")
        elif target.endswith("/events"):
            assert call.kwargs["params"]["calendar_ids"] == CALENDAR
        else:
            assert target.endswith("/user-calendars/" + CALENDAR)
    return populated, denied, empty


@pytest.mark.parametrize("provider,width", [("google_calendar", 390), ("yandex_calendar", 1280)])
def test_workspace_month_across_renewal(monkeypatch, provider, width):
    populated, denied, empty = _page(monkeypatch, provider)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 800}, timezone_id="Asia/Tokyo")
        page.route("**/*", lambda route: route.abort())
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def show(html):
            page.set_content(html)
            page.add_script_tag(path=SCRIPT)
            expect(page.locator("[data-task-calendar]")).to_be_visible()

        show(populated)
        day = page.locator('[data-day-iso="2026-03-03"]')
        expect(day.locator(".task-calendar-entry--event")).to_have_text("23:00 Standup")
        expect(page.locator(".task-calendar-entry--event")).to_have_count(1)
        day.press("Enter")
        detail = page.locator("[data-calendar-day-list]")
        expect(detail).to_contain_text("Standup")
        expect(detail).to_contain_text("23:00")
        show(denied)
        expect(page.locator(".task-calendar-entry--event")).to_have_count(0)
        expect(page.locator("[data-calendar-event-status=reauth] a")).to_have_attribute(
            "href", "/web/settings?tab=connections"
        )
        assert "not for display" not in page.content()
        show(empty)
        expect(page.locator("[data-calendar-event-status=reauth]")).to_have_count(0)
        expect(page.locator(".task-calendar-entry--event")).to_have_count(0)
        day.press("Enter")
        expect(page.locator("[data-calendar-day-empty]")).to_be_visible()
        assert not errors
        browser.close()
