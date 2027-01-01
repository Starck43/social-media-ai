"""Rendered Yandex Mail settings contracts for account-scoped actions."""

import pytest
from bs4 import BeautifulSoup

from app.integrations.catalog import PROVIDERS
from tests.shared.settings_layout_fixtures import environment

__source_only__ = True

OAUTH = "/web/settings/mail-connections/yandex_mail/oauth/start"
CONNECTIONS = "/web/settings/workspace-connections"


def _mailbox(connection_id, state, *, method="oauth2", provider="yandex_mail", active=True):
    return dict(
        id=connection_id,
        state=state,
        state_label=state,
        auth_method=method,
        provider_id=provider,
        account_login=f"user{connection_id}@example.test",
        label=f"Mailbox {connection_id}",
        checked_at=None,
        check_detail=None,
        is_active=active,
    )


def _render(rows, *, dialog=True, writable=True, management_only=False, configured=True):
    html = (
        environment()
        .get_template("web/_mail_connections.html")
        .render(
            card=dict(
                card_key="yandex_mail",
                provider_forms=(PROVIDERS["yandex_mail"],),
                management_only=management_only,
            ),
            workspace_connection_rows=rows,
            workspace_providers=(PROVIDERS["yandex_mail"],),
            workspace_connection_write=writable,
            yandex_mail_oauth_configured=configured,
            source_connect="yandex_mail",
            settings_dialog=dialog,
            csrf="mail-csrf",
        )
    )
    return BeautifulSoup(html, "html.parser")


def test_settings_mail_has_direct_add_and_scoped_renewal_before_confirmed_disconnects():
    page = _render(
        [
            _mailbox(1, "verified"),
            _mailbox(2, "reauth"),
            _mailbox(3, "error"),
            _mailbox(4, "verified", provider="mailru_mail"),
            _mailbox(5, "verified", active=False),
        ]
    )

    assert "Яндекс Почта подключена" in page.select_one(".connector-summary [role=status]").get_text()
    assert not page.select("details, input[type=password]")
    assert [row["data-workspace-connection"] for row in page.select("article")] == ["1", "2", "3"]
    renew, add = page.select(f'form[action="{OAUTH}"][data-connect-navigate]')
    assert renew.select_one('input[name="connection_id"]')["value"] == "2"
    assert "user2@example.test" in renew.select_one("button.ui-button-icon")["aria-label"]
    assert add.select_one('input[name="connection_id"]') is None
    assert "Добавить ящик" in add.get_text()
    assert page.select_one(f'form[action="{CONNECTIONS}/3/check"] button.ui-button-icon')

    footer = page.select_one(".connector-danger-footer")
    assert add.find_next("div", class_="connector-danger-footer") is footer
    assert not page.select('article form[action$="/disable"]')
    disconnects = footer.select("form")
    assert [form["action"] for form in disconnects] == [f"{CONNECTIONS}/{i}/disable" for i in (1, 2, 3)]
    for i, form in enumerate(disconnects, 1):
        assert f"user{i}@example.test" in form["data-confirm-title"]
        assert f"Mailbox {i}" in form["data-confirm"]
        assert "Письма в Яндекс Почте сохранятся" in form["data-confirm"]
        assert form["data-confirm-label"] == "Отключить"
    assert {field["value"] for field in page.select('input[name="_csrf"]')} == {"mail-csrf"}


@pytest.mark.parametrize("writable", [True, False])
def test_management_only_permits_disconnect_with_write_access_and_has_no_sign_in(writable):
    page = _render([_mailbox(2, "reauth")], writable=writable, management_only=True)
    assert not page.select(f'form[action="{OAUTH}"], input[type=password]')
    assert bool(page.select(f'form[action="{CONNECTIONS}/2/disable"]')) is writable


def test_legacy_password_repair_and_sources_oauth_transport_remain_available():
    legacy = _render([_mailbox(2, "reauth", method="app_password")])
    repair = legacy.select_one(f'article details form[action="{CONNECTIONS}"]')
    assert repair.select_one('input[name="connection_id"]')["value"] == "2"
    assert repair.select_one('input[name="method"]')["value"] == "app_password"
    assert repair.select_one('input[type="password"]')

    sources = _render([_mailbox(2, "reauth")], dialog=False)
    renewal = sources.select_one(f'form[action="{OAUTH}?from_sources=1"]')
    assert renewal["target"] == "_blank"
    assert renewal.has_attr("data-connect-external")
    assert renewal.select_one('input[name="connection_id"]')["value"] == "2"
