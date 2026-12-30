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
