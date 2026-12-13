"""Actor-scoped, credential-free provider boundary. No SDK, transport or grant is active by default."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from .contract import ExternalTaskError, ProviderUnavailable, SourceAvailability


@dataclass(frozen=True)
class Installation:
    tenant_id: int
    actor_id: int
    connection_id: int
    provider: str
    namespace: str  # verified Jira cloudId or Slack team_id
    subject: str  # accountId or Slack user ID
    hostname: str  # verified site / workspace domain, never a request destination


@dataclass(frozen=True)
class Grant:
    installation: Installation
    scopes: frozenset[str]
    resources: frozenset[str]  # Jira project IDs or selected Slack channel IDs
    consent: bool = False
    released: bool = False  # deployment switch, not OAuth metadata


@dataclass(frozen=True)
class Response:
    status: int
    data: dict[str, Any] = field(default_factory=dict, repr=False)


class Gateway(Protocol):
    """Deployment seam. Recheck actor/tenant, bind the secret privately and never retry POST."""

    async def resolve(self, installation: Installation) -> Grant: ...

    async def request(
        self,
        installation: Installation,
        method: str,
        url: str,
        *,
        expected: Grant,
        params: dict | None = None,
        json: dict | None = None,
    ) -> Response: ...


async def require(gateway: Gateway, installation: Installation, *scopes: str) -> Grant:
    grant = await gateway.resolve(installation)
    if grant.installation != installation or not set(scopes).issubset(grant.scopes):
        raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
    return grant


async def read(gateway: Gateway, installation: Installation, url: str, params: dict, *scopes: str) -> dict:
    """Retry a transient GET at most once. Leave rate limiting to the caller; no sleeps in a request."""
    for attempt in range(2):
        expected = await require(gateway, installation, *scopes)
        try:
            response = await gateway.request(installation, "GET", url, expected=expected, params=params)
        except (TimeoutError, ConnectionError):
            if attempt:
                raise ProviderUnavailable() from None
            continue
        except (OSError, ValueError):
            raise ProviderUnavailable() from None
        if response.status == 200 and isinstance(response.data, dict):
            return response.data
        if response.status in (401, 403, 404):
            raise ProviderUnavailable(SourceAvailability.REAUTH_REQUIRED)
        if response.status == 429:
            raise ExternalTaskError("provider_rate_limited")
        if response.status not in (502, 503, 504):
            raise ProviderUnavailable(SourceAvailability.PROVIDER_ERROR)
    raise ProviderUnavailable()
