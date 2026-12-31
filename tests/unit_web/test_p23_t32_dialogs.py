"""Settings connection dialogs using strict Jinja and synthetic actor-owned rows."""

from datetime import datetime, timezone

import pytest
from bs4 import BeautifulSoup

from app.integrations.catalog import WORKSPACE_PROVIDERS
from tests.shared.settings_layout_fixtures import context, environment

__source_only__ = True


def render(key, card, **values):
    ctx = context("connections")
    ctx.update(
        card=dict(plan_allowed=True, rows=[], **card),
        source_connect=key,
        settings_dialog=True,
        service_state="connected",
        workspace_connection_write=True,
        workspace_providers=WORKSPACE_PROVIDERS,
    )
    ctx.update(values)
    doc = BeautifulSoup(environment().get_template("web/_source_connect_card.html").render(**ctx), "html.parser")
    for template in doc.select("template"):
        template.decompose()
    return doc


def mail(key, state="verified", **values):
    provider = next(p for p in WORKSPACE_PROVIDERS if p.id == key)
    row = dict(
        id=31,
        provider_id=key,
        account_login="mail@example.test",
        label="Account-technical",
        state=state,
        state_label="IMAP diagnostic",
        check_detail="internal status",
        auth_method="oauth2",
        is_active=True,
        checked_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    card = dict(
        platform="email",
        title=provider.label,
        card_key=key,
        provider_forms=[provider],
        mail_count=1,
        mail_attention=False,
        mail_unverified=state != "verified",
    )
    return render(
        key,
        card,
        workspace_connection_rows=[row],
        yandex_mail_oauth_configured=True,
        mailru_mail_oauth_configured=True,
        **values,
    )


@pytest.mark.parametrize("key", ["yandex_mail", "mailru_mail"])
def test_healthy_mail_has_one_address_and_one_access_mode(key):
    doc = mail(key)
    text = doc.get_text(" ", strip=True)
    assert text.count("mail@example.test") == text.count("Только чтение") == 1
    assert not any(
        s in text for s in ("Account-technical", "IMAP", "UTC", "internal status", "OAuth", "Отправка писем")
    )
    assert doc.select_one(".connector-summary svg") and not doc.select('form[action$="/check"]')
    assert doc.select_one(
        f'details[data-connector-add]:not([open]) form[data-connect-navigate][action$="/{key}/oauth/start"]'
    )
    disable = doc.select_one('form[data-confirm][action$="/31/disable"]')
    assert disable.find_parent("details") is None
    assert doc.select("form")[-1] == disable
    assert all(form["method"] == "post" and form.select_one('input[name="_csrf"]') for form in doc.select("form"))


@pytest.mark.parametrize("state", ["error", "unverified", "reauth"])
def test_mail_recovery_and_reader_permissions(state):
    doc = mail("yandex_mail", state, service_state="renew")
    assert not doc.select(".connector-summary")
    action = "/oauth/start" if state == "reauth" else "/check"
    assert doc.select_one(f'form[action$="{action}"]').find_parent("details") is None
    assert not mail("yandex_mail", state, workspace_connection_write=False).select("form")


def test_gmail_keeps_preview_and_confirmation_without_repeating_success():
    card = dict(
        platform="email",
        card_key="gmail",
        title="Gmail",
        gmail_oauth_offer=True,
        gmail_oauth_account="mail@example.test",
        gmail_oauth_state="verified",
        gmail_oauth_tenant=7,
        gmail_oauth_actor=101,
        gmail_oauth_csrf="csrf",
        mail_count=0,
        mail_attention=False,
        mail_unverified=False,
    )
    doc = render("gmail", card, workspace_connection_rows=[])
    assert doc.select_one(".connector-summary bdi").get_text() == "mail@example.test"
    assert doc.get_text().count("Только чтение") == 1
    assert doc.select_one('form[action$="/preview"]') and doc.select_one('form[action$="/disconnect"][data-confirm]')
    assert doc.select_one('details:not([open]) a[href="https://myaccount.google.com/connections"]')


@pytest.mark.parametrize("key", ["google_calendar", "yandex_calendar"])
@pytest.mark.parametrize("read_only", [True, False])
def test_calendar_mode_and_actions_survive_compact_view(key, read_only):
    row = dict(
        id=25,
        provider=key,
        auth_method="oauth2",
        calendar_id="work@example.test",
        state="verified",
        read_only=read_only,
    )
    doc = render(
        key,
        dict(platform=key, title="Calendar"),
        calendar_connections=[row],
        calendar_can_create=True,
        calendar_can_update=True,
        calendar_can_delete=True,
        google_calendar_oauth_configured=True,
        yandex_calendar_oauth_configured=True,
    )
    entry = doc.select_one("[data-calendar-connection]")
    assert entry.select_one(".connector-summary bdi").get_text() == "work@example.test"
    assert entry.select_one(".connector-row-meta").get_text() == ("Только чтение" if read_only else "Чтение и запись")
    assert not any(
        s in doc.get_text() for s in ("Подключённые календари", "Подключено и проверено", "отображаются в планировщике")
    )
    for suffix in ("choose", "sync", "disconnect"):
        assert entry.select_one(f'form[action$="/25/{suffix}"] input[name="_csrf"]')
    assert entry.select_one('form[data-confirm][action$="/disconnect"]').find_parent("details") is None
    renew = entry.select_one('details[data-calendar-renew="25"]:not([open]) form[data-connect-navigate]')
    assert renew.select_one('input[name="connection_id"]')["value"] == "25"
    add = doc.select_one("details[data-connector-add]:not([open]) form[data-connect-navigate]")
    assert not add.select_one('input[name="connection_id"]')
    if key == "yandex_calendar":
        for form in (add, renew):
            assert not form.select('input[name="write_consent"], input[value="read_write"], input[type="password"]')
            assert "только для чтения" in form.get_text() or "только чтение" in form.get_text()
        return
    assert renew.select_one('input[name="access_mode"][checked]')["value"] == (
        "read_only" if read_only else "read_write"
    )
    assert renew.select_one('input[name="write_consent"]:not([checked])')
    assert add.select_one('input[name="access_mode"][value="read_only"][checked]')


def test_legacy_oauth_path_offers_a_fresh_selection_without_overwriting_existing_calendar():
    doc = render(
        "yandex_calendar",
        dict(platform="yandex_calendar", title="Calendar"),
        calendar_connections=[
            dict(
                id=25,
                provider="yandex_calendar",
                auth_method="oauth2",
                calendar_id="/calendars/fixture/work/",
                state="reauth",
                read_only=True,
            )
        ],
        calendar_can_create=True,
        yandex_calendar_oauth_configured=True,
    )
    panel = doc.select_one('details[data-calendar-renew="25"][open]')
    assert "Старое подключение сохранится" in panel.get_text()
    assert not panel.select_one('input[name="connection_id"]')
    assert panel.select_one('form[action$="/yandex/oauth/start"] input[name="_csrf"]')
