"""Catalog configuration contracts without Platform.params, doubled I/O boundaries only."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.models import Platform
from app.services.social.platform_config import (
    PlatformConfigurationError,
    catalog_platform_config,
    initial_platform_params,
    load_platform_config,
    require_platform_param,
)
from app.types import PlatformType

__source_only__ = True


def test_platform_model_drops_params_and_keeps_type_directory():
    assert "params" not in Platform.__table__.columns.keys()
    assert {"user_id", "tenant_id"}.isdisjoint(Platform.__table__.columns.keys())
    assert any(c.name == "uq_platforms_type" for c in Platform.__table__.constraints)


def test_catalog_configs_are_fresh_copies_and_preserve_overrides():
    first = catalog_platform_config("vk")
    second = catalog_platform_config("vk")
    assert first["api_version"] == "5.199"
    first["api_version"] = "custom"
    assert second["api_version"] == "5.199"

    source = {"api_version": "custom", "options": {"nested": [1]}}
    params = initial_platform_params("vk", source)
    params["options"]["nested"].append(2)
    assert source["options"]["nested"] == [1]
    assert params["api_version"] == "custom"


@pytest.mark.parametrize(
    ("platform_obj", "default_kind"),
    [
        (NS(platform_type=PlatformType.VK, is_active=False), "vk"),
        (NS(is_active=True), None),
        (NS(platform_type="unknown", is_active=True), None),
    ],
)
def test_incomplete_or_inactive_platform_fails_closed(platform_obj, default_kind):
    with pytest.raises(PlatformConfigurationError):
        require_platform_param(platform_obj, "api_base_url", default_kind=default_kind)


async def test_global_lookup_reads_catalog_for_active_platform(monkeypatch):
    row = NS(platform_type=PlatformType.VK, is_active=True)
    query = AsyncMock(return_value=[row])
    monkeypatch.setattr(Platform.objects, "get_by_type", query)
    loaded = await load_platform_config("vk")
    assert loaded["api_version"] == "5.199"
    assert loaded["api_base_url"] == "https://api.vk.com/method"
    query.assert_awaited_with(PlatformType.VK, is_active=None)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [NS(), NS()],
        [NS(platform_type=PlatformType.VK, is_active=False)],
    ],
)
async def test_missing_duplicate_and_disabled_catalog_fail_closed(monkeypatch, rows):
    monkeypatch.setattr(Platform.objects, "get_by_type", AsyncMock(return_value=rows))
    with pytest.raises(PlatformConfigurationError):
        await load_platform_config("vk")


async def test_vk_request_params_come_from_catalog(monkeypatch):
    from app.services.social.vk_client import VKClient
    from app.types import SourceType

    platform = NS(platform_type=PlatformType.VK, is_active=True)
    client = VKClient(platform)
    monkeypatch.setattr(client, "_token", lambda: "synthetic-token")
    source = NS(external_id="-1", source_type=SourceType.GROUP, params={}, last_checked=None)
    assert client._build_params(source, "wall.get")["v"] == "5.199"


async def test_telegram_channel_uses_shared_endpoint_and_blocks_missing_config(monkeypatch):
    from app.channels import telegram

    monkeypatch.setattr(
        telegram,
        "load_platform_config",
        AsyncMock(return_value={"api_base_url": "https://tg.custom.invalid/"}),
    )
    channel = telegram.TelegramChannel(token="synthetic")
    assert await channel._api("getMe") == "https://tg.custom.invalid/botsynthetic/getMe"
    monkeypatch.setattr(
        telegram,
        "load_platform_config",
        AsyncMock(side_effect=PlatformConfigurationError("platform_inactive")),
    )
    assert (await channel.send_part("1", "hello"))["outcome"] == "blocked"


async def test_capability_endpoint_guard_rechecks_catalog_before_io(monkeypatch):
    from app.channels import telegram

    channel = telegram.TelegramChannel(token="synthetic", expected_api_base="https://api.telegram.org")
    monkeypatch.setattr(
        telegram,
        "load_platform_config",
        AsyncMock(return_value={"api_base_url": "https://changed.invalid"}),
    )

    def forbidden_http(**kwargs):
        raise AssertionError("Configuration change must block before HTTP")

    monkeypatch.setattr(telegram.httpx, "AsyncClient", forbidden_http)
    assert (await channel.send_part("1", "hello"))["outcome"] == "blocked"


async def test_oauth_uses_shared_authorize_token_and_callback_urls(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from app.core.config import settings
    from app.services.social import vk_oauth

    config = initial_platform_params(
        "vk",
        {
            "oauth_base_url": "https://auth.shared.invalid",
            "oauth_token_url": "https://auth.shared.invalid/token",
            "redirect_uri": "https://callback.shared.invalid/social",
        },
    )
    monkeypatch.setattr(vk_oauth, "load_platform_config", AsyncMock(return_value=config))
    monkeypatch.setattr(settings, "VK_APP_ID", "synthetic")
    monkeypatch.setattr(settings, "VK_OAUTH_ALLOWED_HOSTS", "auth.shared.invalid")
    pending = AsyncMock()
    monkeypatch.setattr(vk_oauth, "_store_pending", pending)
    url = await vk_oauth.build_authorize_url(1, user_id=1)
    assert url.startswith("https://auth.shared.invalid/authorize?")
    assert parse_qs(urlsplit(url).query)["redirect_uri"] == ["https://callback.shared.invalid/social"]
    assert "ignored-env" not in url
    with pytest.raises(ValueError, match="callback must match"):
        await vk_oauth.build_authorize_url(1, user_id=1, redirect_uri="https://override.invalid")
    pending.assert_awaited_once()
    response = NS(raise_for_status=lambda: None, json=lambda: {"ok": True})
    post = AsyncMock(return_value=response)

    class Client:
        async def __aenter__(self):
            return NS(post=post)

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(vk_oauth.httpx, "AsyncClient", lambda **kwargs: Client())
    assert await vk_oauth._post_form({"grant_type": "synthetic"}) == {"ok": True}
    assert post.await_args.args[0] == "https://auth.shared.invalid/token"


async def test_oauth_authorize_query_encodes_untrusted_parameter_delimiters(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from app.services.social import vk_oauth

    config = initial_platform_params(
        "vk",
        {"redirect_uri": "https://callback.shared.invalid/social&next=value"},
    )
    monkeypatch.setattr(vk_oauth, "load_platform_config", AsyncMock(return_value=config))
    pending = AsyncMock()
    monkeypatch.setattr(vk_oauth, "_store_pending", pending)
    url = await vk_oauth.build_authorize_url(
        1,
        user_id=1,
        app_id="synthetic&scope=forged",
        scope="read write&redirect_uri=https://evil.invalid",
    )
    params = parse_qs(urlsplit(url).query, strict_parsing=True)
    assert params["client_id"] == ["synthetic&scope=forged"]
    assert params["scope"] == ["read write&redirect_uri=https://evil.invalid"]
    assert params["redirect_uri"] == ["https://callback.shared.invalid/social&next=value"]
    assert len(params["state"]) == 1
    pending.assert_awaited_once()
