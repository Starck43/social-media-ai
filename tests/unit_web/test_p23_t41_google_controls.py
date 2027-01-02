"""Google Calendar controls keep authorization and removal scoped to their target."""

import pytest
from bs4 import BeautifulSoup

from tests.shared.settings_layout_fixtures import environment

__source_only__ = True

CALENDARS = "/web/settings/calendar-connections"
START = f"{CALENDARS}/google/start"
DISCONNECT_ALL = f"{CALENDARS}/google/disconnect-all"


def _calendar(connection_id, calendar_id, read_only=True):
    return {
        "id": connection_id,
        "provider": "google_calendar",
        "auth_method": "oauth2_readonly" if read_only else "oauth2",
        "calendar_id": calendar_id,
        "read_only": read_only,
        "state": "verified",
    }


def _render(rows, **overrides):
    html = (
        environment()
        .get_template("web/_google_calendar_connections.html")
        .render(
            **{
                "card": {"platform": "google_calendar", "title": "Google Календарь"},
                "calendar_connections": rows,
                "source_connect": True,
                "settings_dialog": True,
                "google_calendar_oauth_configured": True,
                "google_calendar_revision": "calendar-revision",
                "calendar_can_create": True,
                "calendar_can_update": True,
                "calendar_can_delete": True,
                "calendar_selected_connection_id": 25,
                "csrf": "calendar-csrf",
                **overrides,
            }
        )
    )
    return BeautifulSoup(html, "html.parser")


def _hidden_fields(form):
    return {field["name"]: field["value"] for field in form.select('input[type="hidden"][name]:not([disabled])')}


def test_compact_rows_submit_immutable_calendar_and_separate_actions():
    page = _render([_calendar(25, "primary"), _calendar(26, "shared@example.test", read_only=False)])
    rows = page.select("article[data-calendar-connection]")
    assert [row["data-calendar-connection"] for row in rows] == ["25", "26"]
    for row, calendar_id, mode in zip(rows, ("primary", "shared@example.test"), ("read_only", "read_write")):
        connection_id = row["data-calendar-connection"]
        expected = {
            "_csrf": "calendar-csrf",
            "connection_id": connection_id,
            "calendar_id": calendar_id,
            "access_mode": mode,
        }
        access = row.select_one(f'form[data-calendar-access="{mode}"][data-connect-navigate]')
        assert access["action"] == START and _hidden_fields(access) == expected
        assert access.select_one('input[name="write_consent"][disabled]')["value"] == "on"
        assert access.select_one('[aria-checked="true"]')["data-popover-option"] == mode
        assert [option["data-popover-option"] for option in access.select('[role="menuitemradio"]')] == [
            "read_only",
            "read_write",
        ]
        assert not row.select("form[data-calendar-renew]")
        assert access.find_parent(attrs={"data-connector-menu": True})
        for action in ("sync", "disconnect"):
            form = row.select_one(f'form[action="{CALENDARS}/{connection_id}/{action}"]')
            assert _hidden_fields(form) == {"_csrf": "calendar-csrf", "provider": "google_calendar"}
            assert form.has_attr("data-confirm") == (action == "disconnect")
        assert not row.select("details")
    assert rows[0].select_one("bdi").get_text() == "Основной календарь Google"
    assert rows[0].select_one(".connector-row-meta").get_text() == "Основной"
    assert not rows[0].select_one('form[action$="/choose"]')
    assert rows[1].select_one('form[action$="/26/choose"]')
    add, disconnect = page.select("form")[-2:]
    assert add["action"] == START and add.has_attr("data-connect-navigate")
    assert add.find_parent("details") is None
    assert add.select_one("button").get_text() == "Подключить календарь"
    assert not add.select("details")
    assert {field["name"] for field in add.select("input[name]")} == {"_csrf", "choose"}
    assert _hidden_fields(add) == {"_csrf": "calendar-csrf", "choose": "1"}
    assert disconnect["action"] == DISCONNECT_ALL and disconnect.has_attr("data-confirm")
    assert _hidden_fields(disconnect) == {"_csrf": "calendar-csrf", "revision": "calendar-revision"}


@pytest.mark.parametrize("can_manage", [True, False])
def test_single_calendar_only_exposes_service_disconnect_to_authorized_actor(can_manage):
    page = _render(
        [_calendar(25, "primary")],
        calendar_can_create=can_manage,
        calendar_can_update=can_manage,
        calendar_can_delete=can_manage,
    )
    assert bool(page.select("form")) == can_manage
    assert not page.select('article form[action$="/disconnect"]')
    assert bool(page.select_one(f'form[action="{DISCONNECT_ALL}"][data-confirm]')) == can_manage


def test_fallback_row_never_submits_display_label_as_calendar_id():
    page = _render(
        [],
        workspace_connection_rows=[
            {"id": 25, "provider_id": "google_calendar", "is_active": True, "state": "reauth", "label": "Work"},
        ],
    )
    assert page.select_one('[data-calendar-connection="25"] bdi').get_text() == "Work"
    assert not page.select(f'[data-calendar-access], [data-calendar-renew], form[action="{DISCONNECT_ALL}"]')
    assert "Обновите список календарей" in page.get_text()


def test_sources_oauth_retains_external_return():
    page = _render([_calendar(25, "primary")], settings_dialog=False)
    forms = page.select(f'form[action="{START}?from_sources=1"]')
    assert len(forms) == 2
    assert all(form.has_attr("data-connect-external") and form["target"] == "_blank" for form in forms)
    assert not page.select("[data-connect-navigate]")


@pytest.mark.parametrize("read_only", [True, False])
def test_google_recovery_keeps_exact_binding_and_write_consent(read_only):
    row = _calendar(25, "private@example.test", read_only=read_only)
    row["state"] = "reauth"
    page = _render([row])
    renew = page.select_one('form[data-calendar-renew="25"][data-connect-navigate]')
    assert renew["action"] == START
    assert _hidden_fields(renew) == {
        "_csrf": "calendar-csrf",
        "connection_id": "25",
        "calendar_id": "private@example.test",
        "access_mode": "read_only" if read_only else "read_write",
    }
    consent = renew.select_one('button[name="write_consent"][data-confirm]')
    assert (consent["value"] if consent else None) == ("on" if not read_only else None)
    assert renew.find_parent(attrs={"data-connector-menu": True})
