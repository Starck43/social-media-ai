"""Yandex Calendar write is opt-in and gated independently of read access."""

from urllib.parse import parse_qs, urlsplit

import pytest

from app.core.config import settings
from app.services.commands.ledger import RUNTIME_KILL_SWITCHES
from app.web import settings as web
from tests.unit_web.test_p23_t32_dialogs import render
from tests.unit_web.test_p23_t34_yandex_connect import browser, request  # noqa: F401

__source_only__ = True


def test_add_and_renew_default_to_read_without_inherited_consent():
    doc = render(
        "yandex_calendar",
        dict(platform="yandex_calendar", title="Calendar"),
        calendar_connections=[
            dict(
                id=8,
                provider="yandex_calendar",
                calendar_id="work",
                auth_method="oauth2",
                state="verified",
                read_only=False,
            )
        ],
        calendar_can_create=True,
        calendar_can_update=True,
        calendar_can_delete=True,
        yandex_calendar_oauth_configured=True,
        yandex_calendar_write_enabled=True,
    )
    forms = doc.select('form[action$="/yandex/oauth/start"]')
    assert len(forms) == 2
    for form in forms:
        assert form.select_one('[name="access_mode"]:checked')["value"] == "read_only"
        assert form.select_one('[name="access_mode"][value="read_write"]:not([checked])')
        assert form.select_one('input[name="write_consent"][value="on"]:not([checked])')


@pytest.mark.parametrize(
    "enabled,kill,mode,agree,allowed",
    [
        (False, False, "read_write", True, False),
        (True, True, "read_write", True, False),
        (True, False, "read_only", True, False),
        (True, False, "read_write", False, False),
        (True, False, "read_write", True, True),
    ],
)
async def test_write_grant_requires_exact_explicit_choice(browser, monkeypatch, enabled, kill, mode, agree, allowed):
    monkeypatch.setattr(settings, "CALENDAR_EVENT_WRITE_ENABLED", enabled)
    monkeypatch.setitem(RUNTIME_KILL_SWITCHES, "calendar.event_write.v1", kill)
    form = {"_csrf": browser.csrf.generate_token(), "access_mode": mode}
    if agree:
        form["write_consent"] = "on"
    start = await web.yandex_calendar_oauth_start(request(browser, form=form))
    url = urlsplit(start.headers["location"])
    assert start.status_code == 303
    if not allowed:
        assert not url.netloc and "state" not in parse_qs(url.query)
        return
    assert url.hostname == "oauth.yandex.ru"
    assert set(parse_qs(url.query)["scope"][0].split()) == {
        "calendar:calendars.read",
        "calendar:events.read",
        "calendar:events.write",
    }
