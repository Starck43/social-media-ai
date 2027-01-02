"""Calendar management keeps OAuth and removal scoped to the displayed rows."""

import os
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, environment

__source_only__ = True

CALENDARS = "/web/settings/calendar-connections"
START = f"{CALENDARS}/yandex/oauth/start"
DISCONNECT_ALL = f"{CALENDARS}/yandex/disconnect-all"
SETTINGS = "https://fixture.test/web/settings?tab=connections"


def _calendar(connection_id, *, read_only=True, state="verified", **values):
    return {
        "id": connection_id,
        "provider": "yandex_calendar",
        "auth_method": "oauth2",
        "calendar_id": f"calendar-{connection_id}",
        "calendar_label": f"Calendar {connection_id}",
        "read_only": read_only,
        "state": state,
        **values,
    }


def _html(rows, **values):
    return (
        environment()
        .get_template("web/_yandex_calendar_connections.html")
        .render(
            **{
                "calendar_connections": rows,
                "card": {"platform": "yandex_calendar", "title": "Яндекс Календарь"},
                "source_connect": True,
                "settings_dialog": True,
                "yandex_calendar_oauth_configured": True,
                "calendar_can_create": True,
                "calendar_can_update": True,
                "calendar_can_delete": True,
                "calendar_selected_connection_id": 25,
                "yandex_calendar_revision": "calendar-revision",
                "csrf": "calendar-csrf",
                **values,
            }
        )
    )


def _fields(form):
    return {field["name"]: field["value"] for field in form.select("input[name]:not([disabled])")}


def test_calendar_rows_and_service_actions_use_separate_scopes():
    page = BeautifulSoup(
        _html([_calendar(25), _calendar(26, read_only=False)], yandex_calendar_write_enabled=True), "html.parser"
    )
    assert not page.select("details, select")
    assert [row["data-calendar-connection"] for row in page.select("article")] == ["25", "26"]
    for row in page.select("article"):
        connection_id = row["data-calendar-connection"]
        access_mode = "read_only" if connection_id == "25" else "read_write"
        oauth_fields = {"_csrf": "calendar-csrf", "connection_id": connection_id, "access_mode": access_mode}
        access = row.select_one("form[data-calendar-access][data-connect-navigate]")
        assert access["action"] == START and _fields(access) == oauth_fields
        assert (
            access.select_one("[data-connector-submenu]")["aria-label"]
            == f"Доступ к календарю Calendar {connection_id}"
        )
        assert access.select_one('[aria-checked="true"]')["data-popover-option"] == access_mode
        assert [option["data-popover-option"] for option in access.select('[role="menuitemradio"]')] == [
            "read_only",
            "read_write",
        ]
        assert not row.select("form[data-calendar-renew]")  # verified, not a recovery request
        assert access.find_parent(attrs={"data-connector-menu": True})
        assert row.select_one(f'form[action="{CALENDARS}/{connection_id}/sync"]')
        remove = row.select_one(f'form[action="{CALENDARS}/{connection_id}/disconnect"][data-confirm]')
        assert "Убрать календарь" in remove.select_one("button")["aria-label"]

    assert page.select_one(f'form[action="{CALENDARS}/26/choose"]')
    assert not page.select_one(f'form[action="{CALENDARS}/25/choose"]')
    add, disconnect = page.select("form")[-2:]
    assert add["action"] == START and add.select_one("button").get_text() == "Подключить календарь"
    assert _fields(add) == {"_csrf": "calendar-csrf", "choose": "1", "access_mode": "read_only"}
    assert disconnect["action"] == DISCONNECT_ALL and disconnect.has_attr("data-confirm")
    assert _fields(disconnect) == {"_csrf": "calendar-csrf", "revision": "calendar-revision"}
    assert disconnect.select_one("button").get_text() == "Отключить"


@pytest.mark.parametrize("can_manage", [True, False])
def test_single_read_only_calendar_uses_service_disconnect_and_honors_permissions(can_manage):
    page = BeautifulSoup(
        _html(
            [_calendar(25)],
            calendar_can_create=can_manage,
            calendar_can_update=can_manage,
            calendar_can_delete=can_manage,
        ),
        "html.parser",
    )
    assert not page.select('article form[action$="/disconnect"], [data-calendar-access], [name=write_consent]')
    assert bool(page.select_one(f'form[action="{DISCONNECT_ALL}"][data-confirm]')) == can_manage
    assert bool(page.select("form")) == can_manage


def test_existing_write_access_can_be_removed_when_write_gate_is_off():
    page = BeautifulSoup(_html([_calendar(25, read_only=False, state="reauth")]), "html.parser")
    access = page.select_one("[data-calendar-access=read_write]")
    assert access.select_one('[data-popover-option="read_only"]')
    assert not access.select_one("[name=write_consent]") and not page.select_one("[data-calendar-renew]")
    assert _fields(page.select("form")[-2])["access_mode"] == "read_only"


@pytest.mark.parametrize("mode", ["read_only", "read_write"])
def test_calendar_access_popup_blocked_falls_back_with_scoped_fields_and_explicit_consent(mode):
    row = _calendar(25, read_only=(mode == "read_write"))
    step = (
        '<section data-connector-platform="yandex_calendar" data-service-state="connected">'
        f"{_html([row], yandex_calendar_write_enabled=True)}</section>"
    )
    dialogs = (
        environment()
        .from_string(
            '{% from "web/_icons.html" import icon %}'
            '{% include "web/_source_connect_dialog.html" %}{% include "web/_confirm.html" %}'
        )
        .render()
    )
    scripts = ("shell.js", "source-connect.js", "ui-confirm.js")
    tags = "".join(f'<script defer src="/static/js/{script}"></script>' for script in scripts)
    posts = []

    def serve(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.rsplit("/", 1)[-1] in scripts:
            return route.fulfill(path=ROOT / "app" / path.lstrip("/"), content_type="application/javascript")
        if path == START:
            posts.append((request.is_navigation_request(), parse_qs(request.post_data or "")))
            return route.fulfill(content_type="text/html", body="<p>OAuth start</p>")
        if path == "/web/settings" and request.headers.get("x-source-connect") == "yandex_calendar":
            return route.fulfill(content_type="text/html; charset=utf-8", body=step)
        if path == "/web/settings":
            return route.fulfill(
                content_type="text/html; charset=utf-8",
                body=f"""<!doctype html>{tags}
                    <div data-connectors data-connector-user="101" data-connector-workspace="7">
                        <section class="settings-connector-card">
                            <button data-dialog-open="source-connect-dialog" data-source-connect="yandex_calendar">
                                Яндекс Календарь
                            </button>
                        </section>
                    </div>{dialogs}""",
            )
        return route.abort()

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": 390, "height": 800})
        page.set_default_timeout(5000)
        page.context.route("**/*", serve)
        page.goto(SETTINGS)
        page.evaluate("window.open = () => null")
        page.get_by_role("button", name="Яндекс Календарь").click()
        trigger = page.locator("[data-calendar-access] [data-connector-submenu]")
        menu = page.locator("[data-calendar-connection] [data-popover-trigger]")
        option = page.locator(f'[data-calendar-access] [data-popover-option="{mode}"]')
        confirm = page.locator("#ui-confirm")
        menu.press("Enter")
        trigger.press("Enter")
        option.press("Enter")
        fields = {"_csrf": ["calendar-csrf"], "connection_id": ["25"], "access_mode": [mode]}
        if mode == "read_write":
            expect(confirm).to_be_visible()
            assert not posts
            confirm.locator("[data-confirm-cancel]").click()
            expect(page.locator(".connector-current-access")).to_have_text("Только чтение")
            assert not posts and page.url == SETTINGS
            menu.press("Enter")
            trigger.press("Enter")
            option.press("Enter")
            confirm.get_by_role("button", name="Разрешить запись").click()
            fields["write_consent"] = ["on"]
        page.wait_for_url(f"https://fixture.test{START}")
        assert posts == [(True, fields)]
        browser.close()


@pytest.mark.parametrize("read_only", [True, False])
def test_yandex_recovery_only_when_scope_needs_reauthorization(read_only):
    page = BeautifulSoup(
        _html([_calendar(25, read_only=read_only, state="reauth")], yandex_calendar_write_enabled=True), "html.parser"
    )
    renew = page.select_one("form[data-calendar-renew][data-connect-navigate]")
    assert renew["action"] == START
    assert _fields(renew) == {
        "_csrf": "calendar-csrf",
        "connection_id": "25",
        "access_mode": "read_only" if read_only else "read_write",
    }
    assert bool(renew.select_one("button[data-confirm][name=write_consent]")) == (not read_only)
    assert renew.find_parent(attrs={"data-connector-menu": True})
