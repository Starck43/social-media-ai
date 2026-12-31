"""Offline browser exercise of the real task templates, shell and connection dialog."""

from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from app.web.deps import templates

__source_only__ = True
STATIC = Path(__file__).resolve().parents[2] / "app/static"
APP = "https://app.invalid"
PARENT = "/web/tasks/7?embedded=1&tab=manage#plan"


def render(name, **kwargs):
    return templates.env.get_template(f"web/{name}.html").render(
        request=SimpleNamespace(query_params={"embedded": "1"}),
        url_for=lambda _, path: "/static/" + path,
        section="tasks",
        embedded_editor=True,
        csrf="synthetic",
        automation={"platforms": {"vk": "ВКонтакте"}, "sources": [], "scenarios": []},
        **kwargs,
    )


def card(**extra):
    task = {
        "id": 7,
        "version": 3,
        "status": "todo",
        "visibility": "private",
        "priority": "medium",
        "timezone": "Europe/Moscow",
        "title": "Тест мероприятия",
        "description": "Скрытая заметка",
        **extra,
    }
    return render(
        "task_hub_detail",
        task=task,
        actions={"actions": [{"reference": "edit"}]},
        receipts=[],
        can_manage=True,
        event_context="opaque-return",
    )


@pytest.mark.parametrize(
    "params",
    [
        {"plan_values": {"task_type": "social"}},
        {"plan_values": {"task_type": "mail"}},
        {"trigger": {"enabled": False, "cron": "* * * * *"}},
        {"has_scenario": True},
        {"recurrence": "FREQ=WEEKLY"},
        {"editor_draft": {"task_type": "social"}},
    ],
)
def test_automations_are_not_offered_calendar(params):
    assert "data-task-event" not in card(**params)


def test_invalid_or_ambiguous_local_time():
    from app.services.calendar.task_events import TaskEvent

    event = TaskEvent(
        task_id=1,
        connection_id=2,
        expected_version=1,
        start="2027-03-28T02:30",
        end="2027-03-28T03:30",
        timezone="Europe/Berlin",
    )
    for changes in ({}, {"timezone": "bad/zone"}, {"start": "2027-03-28T04:30"}):
        with pytest.raises(ValueError):
            event.model_copy(update=changes).event("Example")


@pytest.mark.parametrize("width", [390, 1366])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("provider", ["google_calendar", "yandex_calendar"])
def test_offline_keyboard_connection_cancel_preview_confirm(width, theme, provider):
    label = ("Яндекс" if provider == "yandex_calendar" else "Google") + " Календарь · Мой"
    renewal = theme == "dark"
    calendar_id = "primary" if provider == "google_calendar" else "/calendars/owner@example.org/work/"
    if provider == "google_calendar":
        submit_name = "Подключить заново через Google" if renewal else "Подключить через Google"
    else:
        submit_name = "Обновить подключение Яндекс Календаря" if renewal else "Подключить Яндекс Календарь"
    detail = card()
    create = render("task_quick_create", timezone_name="Europe/Moscow", form_values={})
    calls = []
    connected = False

    def respond(route):
        nonlocal connected
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "app.invalid":
            return route.fulfill(content_type="application/javascript", body="window.tailwind = {};")
        if url.path.startswith("/static/"):
            asset = STATIC / url.path.removeprefix("/static/")
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=204)
        if url.path == "/web/tasks/new":
            if request.method == "POST":
                calls.append(("create", request.post_data))
                # Playwright cannot intercept a redirected browser request again.
                # Reopen through the same offline routing boundary. The HTTP test checks 303.
                return route.fulfill(content_type="text/html", body=f'<script>location.replace("{PARENT}")</script>')
            return route.fulfill(content_type="text/html; charset=utf-8", body=create)
        if url.path == "/web/tasks/7":
            return route.fulfill(content_type="text/html; charset=utf-8", body=detail)
        if url.path.startswith("/web/settings/calendar-connections/"):
            assert request.method == "POST" and not connected
            data = parse_qs(request.post_data)
            assert data["access_mode"] == ["read_write"] and data["write_consent"] == ["on"]
            assert data.get("connection_id") == (["4"] if renewal else None)
            assert data["calendar_id"] == [calendar_id]
            assert data["_csrf"] == ["synthetic"] and "context" not in data and "start" not in data
            connected = True
            if provider == "google_calendar":
                assert url.path.endswith("/google/start") and url.query == "from_sources=1"
                return route.fulfill(content_type="text/html", body="Synthetic OAuth return")
            assert url.path.endswith("/yandex/connect") and not url.query
            assert data["app_password"] == ["synthetic"] and data["login"] == ["owner@example.org"]
            return route.fulfill(status=303, headers={"Location": "/web/settings?tab=connections"})
        if url.path == "/web/settings":
            assert request.headers["x-source-connect"] == provider
            row = dict(
                id=4,
                provider=provider,
                auth_method="app_password" if provider == "yandex_calendar" else "oauth2",
                calendar_id=calendar_id,
                read_only=False,
                state="verified" if connected else "reauth",
            )
            fragment = render(
                "_source_connect_card",
                source_connect=provider,
                service_state="connected" if connected else ("renew" if renewal else "add"),
                card={"plan_allowed": True, "platform": provider},
                google_calendar_oauth_configured=True,
                calendar_can_create=True,
                calendar_connections=[row] if renewal or connected else [],
            )
            return route.fulfill(content_type="text/html; charset=utf-8", body=fragment)
        if "/event/" in url.path:
            operation = url.path.rsplit("/", 1)[-1]
            assert request.method == "POST" and not url.query
            assert "opaque-return" in request.post_data
            calls.append((operation, request.post_data))
            if operation == "destinations":
                return route.fulfill(
                    json={"choices": [{"id": 4, "label": label}] if connected else [], "connectors": [provider]}
                )
            if operation == "preview":
                return route.fulfill(
                    json={
                        "destination": label,
                        "title": "Тест мероприятия",
                        "start": "03.02.2027 10:00",
                        "end": "03.02.2027 11:00",
                        "timezone": "Europe/Moscow",
                        "confirmation": "signed-preview",
                    }
                )
            assert operation == "confirm" and "signed-preview" in request.post_data
            if renewal and sum(op == "confirm" for op, _ in calls) == 1:
                connected = False
                return route.fulfill(json={"state": "failed", "error_code": "write_refused"})
            return route.fulfill(json={"state": "succeeded"})
        return route.fulfill(status=204)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 860}, color_scheme=theme)
        page.set_default_timeout(4000)
        page.context.route("**/*", respond)
        page.goto(APP + "/web/tasks/new?embedded=1")
        page.locator("#create-title").fill("Встреча")
        expect(page.locator("[data-event-create]")).to_be_hidden()
        assert not calls
        page.locator("[data-event-intent] summary").press("Enter")
        page.locator("[data-event-create]").press("Enter")
        page.wait_for_url(APP + PARENT)
        assert calls[0][0] == "create" and "plan_event=yes" in calls[0][1]
        assert page.evaluate("window.AppTheme.isDark") == (theme == "dark")
        panel = page.locator("[data-task-event]")
        toggle = panel.locator(":scope > summary")
        toggle.press("Enter")
        form = panel.locator("[data-event-form]")
        expect(form).to_be_visible()
        expect(form.locator("[data-event-preview]")).to_be_disabled()
        form.locator('[name="start"]').fill("2027-02-03T10:00")
        form.locator('[name="end"]').fill("2027-02-03T11:00")
        launcher = form.locator(f'[data-source-connect="{provider}"]')

        def connect(renewed):
            launcher.press("Enter")
            step = page.locator(f'#source-connect-dialog [data-connector-platform="{provider}"]')
            expect(step).to_be_visible()
            connector = step.locator("[data-calendar-renew] form" if renewal else "form").first
            expect(connector).to_be_visible()
            if renewed:
                if not renewal and provider == "google_calendar":
                    connector.locator("summary").press("Enter")
                if provider == "yandex_calendar":
                    connector.locator("[name=login]").fill("owner@example.org")
                    connector.locator("[name=app_password]").fill("synthetic")
                    if not renewal:
                        connector.locator("[name=calendar_id]").fill(calendar_id)
                connector.locator("[value=read_write]").check()
                connector.locator("[name=write_consent]").press("Space")
                submit = connector.get_by_role("button", name=submit_name, exact=True)
                if provider == "google_calendar":
                    with page.context.expect_page() as external:
                        submit.press("Enter")
                    external.value.close()
                    # Return through T112's explicit refresh if headless Chromium skipped window focus.
                    refresh = page.locator("[data-connect-refresh]")
                    if refresh.is_visible():
                        refresh.press("Enter")
                else:
                    submit.press("Enter")
                expect(step.locator(".source-connect-success")).to_be_visible()
                assert connected
            with page.expect_response("**/event/destinations"):
                page.keyboard.press("Escape")
            expect(launcher).to_be_focused()
            if not renewed:
                expect(form.locator("[data-event-preview]")).to_be_disabled()

        connect(False)
        connect(True)
        expect(form.locator('[name="start"]')).to_have_value("2027-02-03T10:00")
        assert page.url == APP + PARENT
        choice = form.locator('[name="connection_id"]')
        expect(choice).not_to_be_checked()
        choice.press("Space")
        expect(choice).to_be_checked()
        assert panel.evaluate("el => el.scrollWidth <= el.clientWidth + 2")
        form.locator("[data-event-preview]").press("Enter")
        expect(panel.locator("[data-event-review]")).to_contain_text(label)
        assert "Скрытая заметка" not in panel.inner_text()
        panel.locator("[data-event-cancel]").press("Enter")
        expect(toggle).to_be_focused()
        assert not any(op == "confirm" for op, _ in calls)
        toggle.press("Enter")
        expect(form).to_be_visible()
        expect(form.locator("[data-event-preview]")).to_be_enabled()
        form.locator("[data-event-preview]").press("Enter")
        expect(panel.locator("[data-event-confirm]")).to_be_visible()
        panel.locator("[data-event-confirm]").press("Enter")
        if renewal:
            expect(panel.locator("[data-event-status]")).to_contain_text("Войдите в календарь заново")
            expect(form.locator("[data-event-preview]")).to_be_disabled()
            connect(True)
            expect(form.locator('[name="start"]')).to_have_value("2027-02-03T10:00")
            expect(form.locator('[name="end"]')).to_have_value("2027-02-03T11:00")
            assert page.url == APP + PARENT
            choice.press("Space")
            form.locator("[data-event-preview]").press("Enter")
            expect(panel.locator("[data-event-review]")).to_be_visible()
            expect(panel.locator("#event-review-heading")).to_be_focused()
            expect(panel.locator("[data-event-review]")).to_contain_text(label)
            assert sum(op == "preview" for op, _ in calls) == 3
            assert sum(op == "confirm" for op, _ in calls) == 1
            panel.locator("[data-event-confirm]").press("Enter")
        expect(panel.locator("[data-event-status]")).to_contain_text("Событие добавлено")
        assert sum(op == "confirm" for op, _ in calls) == (2 if renewal else 1)
        browser.close()
