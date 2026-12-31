"""Offline rendered-form contracts for T34's integration of T27 into both entry points."""

from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from tests.shared.settings_layout_fixtures import environment

BASE = "/web/settings/calendar-connections"
CALDAV_ID = "/calendars/fixture@example.test/default/"


def render(*, source=False, configured=True, create=True, update=False, delete=False):
    html = (
        environment()
        .get_template("web/_yandex_calendar_connections.html")
        .render(
            csrf="fixture-csrf",
            source_connect="yandex_calendar" if source else False,
            settings_dialog=not source,
            card={"platform": "yandex_calendar", "title": "Calendar"},
            calendar_can_create=create,
            calendar_can_update=update,
            calendar_can_delete=delete,
            yandex_calendar_oauth_configured=configured,
            calendar_selected_connection_id=11,
            calendar_connections=[
                dict(
                    id=11,
                    provider="yandex_calendar",
                    auth_method="oauth2",
                    state="verified",
                    read_only=True,
                    calendar_id="fixture-rest-calendar",
                ),
                dict(
                    id=22,
                    provider="yandex_calendar",
                    auth_method="app_password",
                    state="verified",
                    read_only=True,
                    calendar_id=CALDAV_ID,
                ),
            ],
        )
    )
    return BeautifulSoup(html, "html.parser")


@pytest.mark.parametrize("source", [False, True], ids=["settings", "sources"])
def test_oauth_add_and_renew_while_manual_neighbor_keeps_its_identity(source):
    doc = render(source=source)
    oauth_forms = [
        form for form in doc.select("form[action]") if urlsplit(form["action"]).path == BASE + "/yandex/oauth/start"
    ]
    targets = []
    for form in oauth_forms:
        target = form.select_one('[name="connection_id"]')
        targets.append(target["value"] if target else "new")
        assert form["method"].lower() == "post"
        assert form.select_one('[name="_csrf"]')["value"] == "fixture-csrf"
        assert parse_qs(urlsplit(form["action"]).query).get("from_sources") == (["1"] if source else None)
        assert not form.select('[name="write_consent"], [value="read_write"], [type="password"]')
    assert sorted(targets) == ["11", "new"]
    manual = doc.select_one(f'[data-calendar-connection="22"] form[action="{BASE}/yandex/connect"]')
    assert manual is not None
    assert manual.select_one('[name="connection_id"]')["value"] == "22"
    assert manual.select_one('[name="calendar_id"]')["value"] == CALDAV_ID
    assert manual.select_one('[name="app_password"][type="password"]')


def test_registration_removed_keeps_oauth_row_without_offering_manual_conversion():
    doc = render(configured=False)
    oauth = doc.select_one('[data-calendar-connection="11"]')
    assert oauth is not None and "fixture-rest-calendar" in oauth.get_text()
    assert not oauth.select('form[action$="/yandex/connect"], form[action*="/oauth/start"]')
    assert doc.select_one('[data-calendar-connection="22"] input[name="app_password"]')


@pytest.mark.parametrize("update,delete", [(False, False), (True, False), (False, True)])
def test_mixed_calendar_rows_do_not_inherit_create_or_neighbor_actions(update, delete):
    doc = render(create=False, update=update, delete=delete)
    # No new or renewal forms. UPDATE operates on either verified calendar,
    # except that choosing the one already selected is not offered. DELETE
    # is independent and only permits disconnecting the exact displayed row.
    expected = set()
    for row in (11, 22):
        if update:
            expected.add(f"{BASE}/{row}/sync")
            if row != 11:
                expected.add(f"{BASE}/{row}/choose")
        if delete:
            expected.add(f"{BASE}/{row}/disconnect")
    forms = doc.select("form[action]")
    assert {form["action"] for form in forms} == expected
    for form in forms:
        assert form["method"].lower() == "post"
        assert form.select_one('[name="_csrf"]')["value"] == "fixture-csrf"
        assert form.find_parent(attrs={"data-calendar-connection": True})["data-calendar-connection"] == (
            form["action"].split("/")[-2]
        )
