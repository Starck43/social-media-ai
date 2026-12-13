"""Model catalog discovery through a mock upstream transport."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from app.services.ai import provider_egress
from app.services.ai.model_discovery import discover_models
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401

pytestmark = pytest.mark.asyncio


async def discover_efforts(provider, ids):
    rows = await discover_models(provider, ids)
    return {mid: tuple(fields["reasoning_efforts"]) for mid, fields in rows.items() if "reasoning_efforts" in fields}


class Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, b'{"data":[{"id":"mercury-3","reasoning":{"supported_efforts":["high"]}}]}', ("high",)),
        (200, b'{"data":[{"id":"mercury-3","reasoning":{"supported_efforts":[]}}]}', ()),
        (
            200,
            b'{"data":[{"id":"mercury-30","supported_reasoning_efforts":["high"]}]}',
            ("instant", "low", "medium", "high"),
        ),
        (200, b"invalid", ("instant", "low", "medium", "high")),
        (401, b"{}", ("instant", "low", "medium", "high")),
    ],
)
async def test_public_catalog(monkeypatch, status, body, expected):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, stream=Body(body))

    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            yield http

    monkeypatch.setattr(provider_egress, "provider_http_client", client)
    provider = SimpleNamespace(api_format="openai", base_url="https://api.inceptionlabs.ai/v1/", is_active=True)
    found = await discover_efforts(provider, {"mercury-3", "unknown"})
    assert found == {"mercury-3": expected}
    (request,) = calls
    assert request.method == "GET" and str(request.url) == "https://api.inceptionlabs.ai/v1/models"
    assert not request.content and not {"authorization", "x-api-key", "api-key", "cookie"} & set(request.headers)


async def test_exact_provider_and_adapter_only(monkeypatch):
    from unittest.mock import AsyncMock

    from app.services.ai import model_discovery

    fetch = AsyncMock()
    monkeypatch.setattr(model_discovery, "_catalog_rows", fetch)
    provider = SimpleNamespace(api_format="openai", is_active=True, base_url="https://zro.moonmath.ai/v1")
    ids = {"deepseek-v4.1-flash", "zai-org/GLM-5.3-Flash"}
    assert await discover_efforts(provider, ids) == {"deepseek-v4.1-flash": ("none", "low", "high", "max")}
    provider.base_url = "https://api.river.ai/v1"
    assert await discover_efforts(provider, ids) == {"zai-org/GLM-5.3-Flash": ("low", "high", "max")}
    provider.api_format = "custom"
    assert await discover_efforts(provider, ids) == {}
    provider.api_format = "openai"
    provider.base_url = "https://openrouter.ai.invalid/api/v1"
    assert await discover_efforts(provider, ids) == {}
    provider.base_url = "https://openrouter.ai/api/v1"
    provider.is_active = False
    assert await discover_efforts(provider, ids) == {}
    fetch.assert_not_awaited()


@pytest.mark.tenancy
async def test_real_catalog_saves_known_levels_and_unknown_default(personal_world):
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import LLMCatalog, LLMModel, LLMProvider
    from app.services.ai.personal_catalog import save_provider_bundle

    actor = personal_world.users[0]
    with tenant_scope(None), permission_scope(actor):
        try:
            result = await save_provider_bundle(
                user_id=actor.id,
                provider={"uid": personal_world.tag, "name": "Synthetic ZRO", "base_url": "https://zro.moonmath.ai/v1"},
                models=[{"name": "Known", "model_id": "deepseek-v4.1-flash"}, {"name": "Unknown", "model_id": "other"}],
            )
            known, unknown = result["saved_model_ids"]
            assert (await LLMModel.objects.get(id=known)).reasoning_efforts == "none,low,high,max"
            assert (await LLMModel.objects.get(id=unknown)).reasoning_efforts is None
        finally:
            await LLMProvider.objects.filter(owner_user_id=actor.id).delete()
            await LLMCatalog.objects.filter(kind="personal", owner_user_id=actor.id).delete()
