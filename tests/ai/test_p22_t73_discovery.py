"""One catalog request imports only representable provider metadata."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.core.permissions import permission_scope
from app.core.tenant_context import tenant_scope
from app.models import LLMCatalog, LLMModel, LLMProvider
from app.services.ai import provider_egress
from app.services.ai.model_discovery import apply_metadata, discover_models
from app.services.ai.personal_catalog import save_provider_bundle
from tests.shared.fixtures.personal_workspace import personal_world  # noqa: F401


@pytest.fixture
def upstream(monkeypatch):
    calls = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"""{"data":[{"id":"one","context_length":120000,"top_provider":{"max_completion_tokens":8000},
            "architecture":{"input_modalities":["text","image","bogus"],"output_modalities":["text"]},
            "supported_endpoints":["chat.completions"],"reasoning":{"supported_efforts":["low"]},
            "pricing":{"prompt":"0.0000001","completion":"0.00000035","input_cache_read":"0.00000001"}},
            {"id":"two","output_modalities":["audio"],"pricing":{"prompt":"0.1","completion":"0.2","overrides":[{}]}},
            {"id":"deepseek-v4.1-flash","max_input_tokens":90000,"max_output_tokens":4000,"mode":"chat"}]}"""

    def respond(request):
        calls.append(request)
        return httpx.Response(200, stream=Stream())

    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            yield http

    monkeypatch.setattr(provider_egress, "provider_http_client", client)
    return calls


@pytest.mark.asyncio
async def test_closed_catalog_key_only_for_exact_origin(upstream):
    provider = SimpleNamespace(
        api_format="openai",
        base_url="https://zro.moonmath.ai/v1",
        is_active=True,
        encrypted_api_key="synthetic",
        auth_header=None,
        owner_user_id=2,
        get_api_key=Mock(return_value="fixture"),
    )
    ids = {"deepseek-v4.1-flash"}
    result = await discover_models(provider, ids)
    assert result["deepseek-v4.1-flash"] == dict(
        context_window_tokens=90000,
        max_output_tokens=4000,
        operation_capabilities=["chat"],
        reasoning_efforts=["none", "low", "high", "max"],
    )
    assert len(upstream) == 1 and upstream[0].headers["authorization"] == "Bearer fixture"
    provider.base_url = "https://zro.moonmath.ai.invalid/v1"
    assert await discover_models(provider, ids) == {}
    provider.get_api_key.assert_called_once()
    provider.base_url = "https://zro.moonmath.ai/v1"
    provider.get_api_key.side_effect = PermissionError
    assert (await discover_models(provider, ids))["deepseek-v4.1-flash"].keys() == {"reasoning_efforts"}
    assert len(upstream) == 1


@pytest.mark.asyncio
@pytest.mark.tenancy
async def test_one_fetch_prices_limits_and_edit(personal_world, upstream):
    actor = personal_world.users[0]
    with tenant_scope(None), permission_scope(actor):
        try:
            result = await save_provider_bundle(
                user_id=actor.id,
                provider={"uid": personal_world.tag, "name": "Synthetic", "base_url": "https://openrouter.ai/api/v1"},
                models=[{"name": "One", "model_id": "one", "max_tokens": 500}, {"name": "Two", "model_id": "two"}],
            )
            a, b = result["saved_model_ids"]
            row = await LLMModel.objects.get(id=a)
            assert row.input_capabilities == ["text", "image"] and row.operation_capabilities == ["chat"]
            assert row.reasoning_efforts == "low" and row.max_tokens == 500
            assert (row.context_window_tokens, row.max_output_tokens) == (120000, 8000)
            assert row.pricing_state == "priced" and row.input_price == Decimal("0.1")
            assert row.output_price == Decimal("0.35") and row.output_cost_per_1k == 0.35
            assert row.cache_read_cost_per_1m == Decimal("0.01")
            tiered = await LLMModel.objects.get(id=b)
            from app.schemas.llm_model import LLMModelUpdate

            assert tiered.model_type == "audio" and tiered.capabilities == ["audio"]
            assert LLMModelUpdate(model_type="text,audio").model_type == "text,audio"
            edit = LLMModelUpdate(name="Edited", model_type=tiered.model_type).model_dump(exclude_unset=True)
            await save_provider_bundle(user_id=actor.id, provider={"id": result["id"]}, models=[{"id": b, **edit}])
            assert (await LLMModel.objects.get(id=b)).model_type == "audio"
            assert tiered.input_price is None and tiered.pricing_state == "undefined"
            await save_provider_bundle(
                user_id=actor.id, provider={"id": result["id"]}, models=[{"id": a, "input_cost_per_1k": 2}]
            )
            assert (await LLMModel.objects.get(id=a)).input_price == 2
            assert len(upstream) == 1 and "authorization" not in upstream[0].headers
        finally:
            await LLMProvider.objects.filter(owner_user_id=actor.id).delete()
            await LLMCatalog.objects.filter(kind="personal", owner_user_id=actor.id).delete()


def test_explicit_zero_and_selected_units():
    data = {"pricing_token_unit": 1000, "input_cost_per_1k": 0, "model_type": "audio"}
    apply_metadata(data, {"rates": {"prompt": "0.000003", "completion": "0.000004"}, "model_type": "text"})
    assert data["input_cost_per_1k"] == 0 and data["output_cost_per_1k"] == Decimal("0.004")
    assert data["model_type"] == "audio"
    for invalid in ("-1", "NaN", "1e999", "1e-40", None, True):
        data = {}
        apply_metadata(data, {"rates": {"prompt": invalid, "completion": "0.002"}})
        assert data == {"pricing_state": "undefined"}
