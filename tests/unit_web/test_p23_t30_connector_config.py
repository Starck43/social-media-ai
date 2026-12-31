"""Unavailable providers must not borrow another connector's client or offer a new grant."""

import pytest

from app.services.connections import provider_oauth as oauth
from app.web.source_connect import calendar_state


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["MAIL", "CALENDAR"])
@pytest.mark.parametrize("client,secret", [("", ""), ("dedicated", ""), ("", "secret"), ("DISK", "secret")])
async def test_yandex_requires_own_pair_before_oauth(monkeypatch, kind, client, secret):
    monkeypatch.setattr(oauth.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(oauth.settings, "YANDEX_DISK_CLIENT_ID", "disk")
    monkeypatch.setattr(oauth.settings, "YANDEX_DISK_CLIENT_SECRET", "disk-secret")
    monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_ID", client)
    monkeypatch.setattr(oauth.settings, f"YANDEX_{kind}_CLIENT_SECRET", secret)
    provider = f"yandex_{kind.lower()}"
    assert not oauth.provider_oauth_configured(provider)
    # Configuration must fail before actor authorization, state allocation or network I/O.
    with pytest.raises(oauth.ProviderOAuthError, match="not_configured"):
        await oauth.start_provider_oauth(provider_id=provider, tenant_id=1, actor_id=2, session_id="")


@pytest.mark.parametrize("provider", ["google_calendar", "yandex_calendar"])
def test_no_calendar_launcher_without_configuration(provider):
    assert calendar_state(provider, [], True, oauth_configured=False) == "unavailable"
    row = {"provider_id": provider, "state": "reauth", "is_active": True}
    assert calendar_state(provider, [row], True, oauth_configured=False) == "unavailable"
    assert calendar_state(provider, [row], True, oauth_configured=True) == "renew"
    row["state"] = "verified"
    assert calendar_state(provider, [row], True, oauth_configured=False) == "connected"


@pytest.mark.asyncio
@pytest.mark.parametrize("superuser", [True, False])
async def test_source_sidebar_missing_calendar_has_no_button(monkeypatch, superuser):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bs4 import BeautifulSoup

    from app.core import database
    from app.integrations.catalog import PROVIDERS
    from app.web import source_connect
    from tests.shared.settings_layout_fixtures import environment

    request = SimpleNamespace(
        state=SimpleNamespace(
            web_user=SimpleNamespace(id=5, is_active=True, is_superuser=superuser),
            tenant_id=2,
            tenant=object(),
        )
    )
    monkeypatch.setattr(oauth.settings, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_ID", "")

    async def catalog_policy(statement):
        assert statement.get_final_froms()[0].name == "connector_providers"
        return set(PROVIDERS) if superuser else set(PROVIDERS) - {"gmail", "google_calendar"}

    @asynccontextmanager
    async def policy_session():
        yield SimpleNamespace(scalars=catalog_policy)

    monkeypatch.setattr(database, "async_session_maker", policy_session)
    monkeypatch.setattr(source_connect, "perms_can", lambda *args: True)
    monkeypatch.setattr(
        source_connect,
        "connection_status",
        AsyncMock(return_value=SimpleNamespace(state="connected", manual_token=False)),
    )
    monkeypatch.setattr(source_connect.workspace_connections, "list_for_actor", AsyncMock(return_value=([], True)))
    monkeypatch.setattr(source_connect.connector_authorizations, "list_reusable", AsyncMock(return_value=([], True)))
    monkeypatch.setattr(source_connect, "load_slack_connections_view", AsyncMock(return_value=[]))
    template = environment().get_template("web/_empty_services_sidebar.html").module
    services = [{"platform": "yandex_calendar", "title": "Яндекс Календарь"}]

    def markup(states):
        return BeautifulSoup(template.service_buttons(services, states, True), "html.parser")

    result = markup(await source_connect.panel_states(request))
    assert not result.select("button")
    assert ("Яндекс Календарь" in result.text) is superuser
    assert ("Не настроен" in result.text) is superuser

    monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_ID", "calendar-only")
    monkeypatch.setattr(oauth.settings, "YANDEX_CALENDAR_CLIENT_SECRET", "secret")
    configured = markup(await source_connect.panel_states(request))
    assert configured.select_one('button[data-source-connect="yandex_calendar"]')
