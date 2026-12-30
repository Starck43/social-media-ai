"""Real callback and PKCE store with synthetic sessions and no network or DB."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import SecretStr
from starlette.requests import Request

from app.admin.csrf import SESSION_ID_KEY
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.integrations.oauth.state import OAuthStateStore
from app.services.file_workspace import folder_picker, yandex_oauth
from app.web.settings import yandex_oauth_callback


@pytest.fixture
def consent(monkeypatch):
    config = yandex_oauth.settings
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "http://localhost")
    monkeypatch.setattr(config, "YANDEX_DISK_CLIENT_ID", "mock-client")
    monkeypatch.setattr(config, "YANDEX_DISK_CLIENT_SECRET", SecretStr("mock-secret"))
    monkeypatch.setattr(yandex_oauth, "_authorize_setup", AsyncMock())
    monkeypatch.setattr(yandex_oauth, "oauth_state_store", OAuthStateStore())
    monkeypatch.setattr(folder_picker, "_pending", {})
    exchange = AsyncMock(return_value={"access_token": "synthetic-private", "scope": "cloud_api:disk.read"})
    monkeypatch.setattr(yandex_oauth, "exchange_yandex_code", exchange)
    return exchange


async def _start(tenant=8, actor=12, session="browser"):
    url = await yandex_oauth.start_yandex_oauth(tenant_id=tenant, actor_id=actor, session_id=session)
    return {k: v for k, (v,) in parse_qs(urlsplit(url).query).items()}


async def test_read_device_separate_from_generic_grants_and_other_owners(consent):
    first = await _start()
    assert first["scope"] == "cloud_api:disk.read" and "optional_scope" not in first
    assert first["force_confirm"] == "yes" and first["code_challenge_method"] == "S256"
    device = first["device_id"]
    assert len(device) == 32 and device.isalnum() and "read only" in first["device_name"]
    assert (await _start(session="another-browser"))["device_id"] == device
    assert (await _start(actor=13))["device_id"] != device
    assert (await _start(tenant=9))["device_id"] != device
    handle = await yandex_oauth.complete_yandex_oauth(
        tenant_id=8, actor_id=12, session_id="browser", state=first["state"], code="one-use", cancelled=False
    )
    assert consent.await_count == 1 and consent.await_args.kwargs["device_id"] == device
    pending = folder_picker.get(handle, "yandex-browse:browser:12:8", consume=True)
    assert pending.credential == "synthetic-private"


@pytest.mark.parametrize(
    "scope,message",
    [
        ("cloud_api:disk.read cloud_api:disk.write", "право записи"),
        ("cloud_api:disk.read synthetic-unknown", "дополнительные права"),
        ("cloud_api:disk.write", "не выдал право чтения"),
        ("", "не выдал право чтения"),
        (None, "Не удалось проверить права"),
        (["cloud_api:disk.read"], "Не удалось проверить права"),
    ],
)
async def test_bad_scope_returns_actionable_private_flash_and_no_picker(consent, scope, message, caplog):
    consent.return_value["scope"] = scope
    state = (await _start())["state"]
    request = Request(
        {
            "type": "http",
            "query_string": f"state={state}&code=private-code".encode(),
            "session": {SESSION_ID_KEY: "browser"},
            "state": {"web_user": SimpleNamespace(id=12, is_active=True), "tenant_id": 8},
        }
    )
    response = await yandex_oauth_callback(request)
    assert (
        response.status_code == 303 and response.headers["location"] == "/settings?tab=connections#conn-ws-yandex_disk"
    )
    assert not folder_picker._pending
    assert message in request.session["_flashes"][-1]["text"]
    assert not any(
        value in caplog.text + str(response.headers) + str(request.session)
        for value in ("synthetic-private", "synthetic-unknown", "private-code", state, "mock-secret")
    )
    await yandex_oauth_callback(request)
    assert "Сеанс подключения истёк" in request.session["_flashes"][-1]["text"]
    consent.assert_awaited_once()


def test_uvicorn_logs_status_and_path_only():
    from app.main import _access_path_only

    target = "/settings/yandex-connections/oauth/callback"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("localhost", "GET", target + "?code=private-code&state=private-state", "1.1", 303),
        None,
    )
    assert _access_path_only(record)
    assert record.getMessage() == f'localhost - "GET {target} HTTP/1.1" 303'
    assert "private-" not in repr(record.args)


@pytest.mark.parametrize(
    "query,message,exchanges",
    [
        ("error=unauthorized_client", "проверить регистрацию и права", 0),
        ("error=invalid_scope", "проверить регистрацию и права", 0),
        ("error=access_denied", "Подключение отменено", 0),
        ("error=private-marker", "ошибке авторизации", 0),
        ("code=", "не выдал код входа", 0),
        ("code=private-marker", "получить токен Диска", 1),
    ],
)
async def test_provider_failure_consumes_bound_state_without_disclosing_errors(consent, query, message, exchanges):
    consent.side_effect = MetadataError("oauth_exchange_failed")
    state = (await _start())["state"]
    request = Request(
        {
            "type": "http",
            "query_string": f"state={state}&{query}&error_description=private-marker".encode(),
            "session": {SESSION_ID_KEY: "browser"},
            "state": {"web_user": SimpleNamespace(id=12, is_active=True), "tenant_id": 8},
        }
    )
    response = await yandex_oauth_callback(request)
    assert response.status_code == 303 and not folder_picker._pending
    assert message in request.session["_flashes"][-1]["text"]
    assert "private-marker" not in str(request.session) + str(response.headers)
    await yandex_oauth_callback(request)
    assert "Сеанс подключения истёк" in request.session["_flashes"][-1]["text"]
    assert consent.await_count == exchanges
