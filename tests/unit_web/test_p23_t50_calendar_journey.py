"""Selected calendar -> real provider adapter -> task grid, without a DB or a provider."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bs4 import BeautifulSoup
from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright

from app.integrations.calendar.google import GoogleCalendar
from app.services.calendar.service import CalendarService
from app.services.workspace import task_surface as surface
from app.web.deps import templates
from tests.calendar.test_p23_t34_yandex_rest import CALENDAR, MEETING, SELECTED, adapter
from tests.shared.settings_layout_fixtures import environment
from tests.unit_web import test_p23_t40_calendar_ui as yandex
from tests.unit_web import test_p23_t41_google_controls as google
from tests.unit_web.test_p20_t10_task_surface import FakeSession

__source_only__ = True
SCRIPT = Path(__file__).resolve().parents[2] / "app/static/js/task-calendar.js"


@pytest.mark.parametrize("provider", [google, yandex], ids=["google", "yandex"])
def test_no_available_calendars_does_not_invent_a_primary(provider):
    if provider is google:
        network = AsyncMock()
        request = network.request
        request.return_value = httpx.Response(200, json={"items": []})
        remote = GoogleCalendar("synthetic", "primary", transport=network)
        controls = google._render([], calendar_selected_connection_id=None)
    else:
        remote, request = adapter({"items": []})
        controls = BeautifulSoup(
            yandex._html([], calendar_selected_connection_id=None, yandex_calendar_write_enabled=True), "html.parser"
        )
    assert len(asyncio.run(remote.discover())) == 0
    request.assert_awaited_once()
    assert request.await_args.args[0] == "GET"
    assert not controls.select(
        "[data-calendar-connection], [data-calendar-renew], [name=connection_id], [name=calendar_id]"
    )
    [start] = controls.select(f'form[action="{provider.START}"]')
    assert not start.select("[name=write_consent]:checked, [name=access_mode][value=read_write]:checked")
    if provider is yandex:
        assert start.select_one("[name=access_mode][value=read_only]:checked")
    else:
        assert start.select_one('[name=choose][value="1"]')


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


@pytest.mark.parametrize("provider", [google, yandex], ids=["google", "yandex"])
def test_popup_renews_only_second_calendar(provider):
    """The popup is a notification; re-fetch the authoritative list in the original tab."""
    key = "google_calendar" if provider is google else "yandex_calendar"
    settings = "https://fixture.test/web/settings?tab=connections"
    scripts = ("shell.js", "source-connect.js")
    tags = "".join(f'<script defer src="/static/js/{script}"></script>' for script in scripts)
    dialog = (
        environment()
        .from_string('{% from "web/_icons.html" import icon %}{% include "web/_source_connect_dialog.html" %}')
        .render()
    )
    shell = f"""<!doctype html>{tags}<div data-connectors data-connector-user="101" data-connector-workspace="7">
        <section class="settings-connector-card">
        <button data-dialog-open="source-connect-dialog" data-source-connect="{key}">Settings</button>
        </section></div>{dialog}"""
    posts = []
    reloads = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.hostname != "fixture.test":
            return route.abort()
        if url.path == provider.START:
            assert req.method == "POST"
            posts.append(parse_qs(req.post_data))
            # Browser-driven navigation keeps the fake callback under route interception.
            callback = settings + "#conn-ws-" + key
            return route.fulfill(content_type="text/html", body=f'<script>location.replace("{callback}")</script>')
        if url.path.rsplit("/", 1)[-1] in scripts:
            return route.fulfill(
                path=SCRIPT.parent / url.path.rsplit("/", 1)[-1], content_type="application/javascript"
            )
        if url.path != "/web/settings":
            return route.abort()
        if not req.headers.get("x-source-connect"):
            return route.fulfill(content_type="text/html; charset=utf-8", body=shell)
        reloads.append(req.headers["x-source-connect"])
        if provider is google:
            rows = [google._calendar(i, f"team{i}@example.invalid") for i in (25, 26)]
        else:
            rows = [yandex._calendar(i) for i in (25, 26)]
        if not posts:
            rows[1]["state"] = "reauth"
        content = google._render(rows) if provider is google else yandex._html(rows)
        return route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<section data-connector-platform="{key}" data-service-state="connected">{content}</section>',
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.context.route("**/*", serve)
        page.goto(settings)
        page.get_by_role("button", name="Settings").click()
        secondary = page.locator('[data-calendar-connection="26"]')
        secondary.locator("[data-popover-trigger]").press("Enter")
        renew = secondary.locator('[data-calendar-renew="26"] button')
        with page.context.expect_page() as returning:
            renew.press("Enter")
        expect(page.locator("[data-calendar-renew]")).to_have_count(0)
        expect(secondary.locator('form[action$="/26/choose"]')).to_have_count(1)
        expect(page.locator('form[action$="/25/choose"]')).to_have_count(0)
        assert returning.value != page and page.url == settings
        expected = {"_csrf": ["calendar-csrf"], "access_mode": ["read_only"], "connection_id": ["26"]}
        if provider is google:
            expected["calendar_id"] = ["team26@example.invalid"]
        assert posts == [expected] and reloads == [key, key]
        browser.close()
