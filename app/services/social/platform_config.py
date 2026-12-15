"""Canonical non-secret platform configuration read from the connector catalog.

Provider constants (`api_base_url`, `api_version`, `oauth_base_url`,
`oauth_token_url`, `auth_type`, `category`, `data_boundary`) live on `Provider`
in `app.integrations.catalog`. Deployment settings supply the VK callback.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from app.integrations.catalog import PLATFORM_PROVIDERS, PROVIDERS


class PlatformConfigurationError(ValueError):
    """A safe, value-free configuration failure suitable for diagnostics."""


def platform_key(value: Any) -> str:
    return str(getattr(value, "db_value", value)).lower()


def _vk_redirect_uri() -> str:
    from pydantic import ValidationError

    try:
        from app.core.config import settings
    except ValidationError:
        # Offline catalog readers may have no deployment settings. Never invent a callback.
        return ""

    override = settings.VK_REDIRECT_URI.strip()
    if override:
        return override
    base = settings.PUBLIC_BASE_URL.strip()
    if not base and settings.ENVIRONMENT == "development":
        base = "http://localhost"
    # The API mount is fixed in app.main. Both OAuth steps validate the resulting URL.
    return base.rstrip("/") + "/api/v1/social/callback" if base else ""


def catalog_platform_config(kind: Any) -> dict[str, Any]:
    """Build non-secret platform configuration from the code-owned catalog."""
    key = platform_key(kind)
    provider = PLATFORM_PROVIDERS.get(key) or PROVIDERS.get(key)
    if provider is None or not provider.api_base_url:
        return {}
    result: dict[str, Any] = {
        "api_base_url": provider.api_base_url,
        "auth_type": provider.auth_type,
        "category": provider.category_key,
        "data_boundary": provider.data_boundary,
    }
    if provider.api_version:
        result["api_version"] = provider.api_version
    if provider.oauth_base_url:
        result["oauth_base_url"] = provider.oauth_base_url
    if provider.oauth_token_url:
        result["oauth_token_url"] = provider.oauth_token_url
    if key == "vk":
        result["redirect_uri"] = _vk_redirect_uri()
    return result


def bootstrap_params() -> dict[str, dict[str, Any]]:
    """Return a deep copy of the catalog platform configuration map."""
    return {key: catalog_platform_config(key) for key in PLATFORM_PROVIDERS}


def initial_platform_params(kind: Any, params: dict | None = None) -> dict[str, Any]:
    """Materialize catalog defaults for `kind`, applying any explicit test overrides."""
    if params is not None and not isinstance(params, dict):
        raise PlatformConfigurationError("platform_params_must_be_object")
    result = catalog_platform_config(kind)
    result.update(deepcopy(params or {}))
    return result


def _resolve_platform_kind(platform: Any, default_kind: str | None = None) -> str:
    if isinstance(platform, str):
        return platform_key(platform)
    for attr in ("platform_type", "name"):
        val = getattr(platform, attr, None)
        if val is not None:
            key = platform_key(val)
            if key in PLATFORM_PROVIDERS or key in PROVIDERS:
                return key
    if default_kind:
        return platform_key(default_kind)
    return ""


def require_platform_param(platform: Any, key: str, *, default_kind: str | None = None) -> str:
    """Read a required constant from the connector catalog for an active platform."""
    if getattr(platform, "is_active", True) is not True:
        raise PlatformConfigurationError("platform_inactive")
    kind = _resolve_platform_kind(platform, default_kind=default_kind)
    if not kind:
        raise PlatformConfigurationError("platform_configuration_missing")
    return require_config_param(catalog_platform_config(kind), key)


def require_config_param(params: dict | None, key: str) -> str:
    """Validate one value from a configuration dictionary."""
    value = params.get(key) if isinstance(params, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise PlatformConfigurationError("platform_configuration_missing")
    value = value.strip()
    if key.endswith("_url") or key == "redirect_uri":
        try:
            url = urlsplit(value)
            valid = url.scheme in ("http", "https") and bool(url.hostname) and not url.username and not url.password
            valid = valid and not url.query and not url.fragment
            url.port
        except ValueError:
            valid = False
        if not valid:
            raise PlatformConfigurationError("platform_api_url_invalid")
        return value.rstrip("/") if key in ("api_base_url", "oauth_base_url") else value
    return value


async def load_platform_config(kind: str) -> dict[str, Any]:
    """Read catalog constants for an active platform from app.integrations.catalog."""
    from app.models import Platform
    from app.types import PlatformType

    platform_type = PlatformType.get_by_value(kind)
    if platform_type is None:
        raise PlatformConfigurationError("platform_unknown")
    rows = await Platform.objects.get_by_type(platform_type, is_active=None)
    if len(rows) != 1:
        raise PlatformConfigurationError("platform_catalog_not_unique")
    platform = rows[0]
    if getattr(platform, "is_active", True) is not True:
        raise PlatformConfigurationError("platform_inactive")
    result = catalog_platform_config(platform_type)
    result["api_base_url"] = require_config_param(result, "api_base_url")
    if platform_key(platform_type) == "vk":
        result["api_version"] = require_config_param(result, "api_version")
    return result
