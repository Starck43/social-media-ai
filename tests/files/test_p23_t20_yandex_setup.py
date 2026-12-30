"""The folder selection deadline starts after a valid one-time callback."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from app.integrations.oauth.state import OAuthStateStore
from app.services.file_workspace import folder_picker, yandex_oauth


@pytest.mark.parametrize("ttl", [180, 86400])
async def test_fresh_bounded_folder_choice_after_authorization(monkeypatch, ttl):
    settings = yandex_oauth.settings
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_ID", "client")
    monkeypatch.setattr(settings, "YANDEX_DISK_CLIENT_SECRET", SecretStr("mock"))
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "http://localhost")
    states = OAuthStateStore()
    monkeypatch.setattr(yandex_oauth, "oauth_state_store", states)
    monkeypatch.setattr(yandex_oauth, "_authorize_setup", AsyncMock())
    exchange = AsyncMock(
        return_value={"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": ttl}
    )
    monkeypatch.setattr(yandex_oauth, "exchange_yandex_code", exchange)
    now = datetime.now(timezone.utc)
    state = states.issue(
        tenant_id=1,
        actor_user_id=2,
        provider_id="yandex_disk",
        connection_id=None,
        browser_session_id="browser",
        setup=("", "/"),
        redirect_uri="http://localhost/settings/yandex-connections/oauth/callback",
        now=now - timedelta(minutes=9),
    )
    assert state.expires_at == now + timedelta(minutes=1)
    args = dict(tenant_id=1, actor_id=2, session_id="browser", state=state.state_token, code="code", cancelled=False)
    handle = await yandex_oauth.complete_yandex_oauth(**args)
    pending = folder_picker.get(handle, "yandex-browse:browser:2:1", consume=True)
    assert pending.credential == "synthetic-access" and "synthetic-refresh" in pending.disk_grant
    assert "synthetic-" not in repr(pending)
    assert min(ttl, 3600) <= (pending.expires_at - now).total_seconds() <= min(ttl, 3600) + 2
    with pytest.raises(yandex_oauth.YandexOAuthError, match="invalid_state"):
        await yandex_oauth.complete_yandex_oauth(**args)
    exchange.assert_awaited_once()
