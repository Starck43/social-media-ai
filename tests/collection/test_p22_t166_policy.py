"""Search bindings and versioned policy read contracts."""

import json

import pytest

from app.services.execution_plan_contracts import ExecutionPlan
from app.services.task_search_recovery import is_social_search
from app.services.tenancy.service_plan_policy import SEARCH_COUNTERS, ServicePlanPolicyError, search_policy

__source_only__ = True


def test_phrase_kept_on_source_still_uses_the_batch():
    plan = ExecutionPlan.model_validate_json(
        json.dumps(
            {
                "bindings": [
                    {"name": "phrase", "resource_id": 1, "capability": "vk.posts.search", "vk_access": {"mode": "api"}}
                ],
                "steps": [{"name": "collect", "operation": "social.collect", "bindings": ["phrase"], "max_items": 2}],
            }
        )
    )
    assert is_social_search(plan)


@pytest.mark.parametrize("value", [-1, None, True, 2.4, "100", 2**64])
def test_limits_are_exact_and_fail_closed(value):
    definition = dict(
        automatic=False, batch=dict.fromkeys(SEARCH_COUNTERS, 10), daily=dict.fromkeys(SEARCH_COUNTERS, 20)
    )
    frozen = search_policy(definition)
    definition["daily"]["comments"] = value
    assert frozen.daily["comments"] == 20
    with pytest.raises(ServicePlanPolicyError, match="invalid_search_policy"):
        search_policy(definition)


@pytest.mark.asyncio
async def test_discovery_continues_empty_and_overlapping_queries_without_restarting_completed_pages(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from cryptography.fernet import Fernet

    from app.core.config import settings
    from app.services.collection import population
    from app.services.social.vk_client import VKClient
    from app.services.task_run_worker import TaskStepUnavailable
    from app.services.task_search_batches import Batch, _encode, current_batch

    monkeypatch.setattr(settings, "PII_ENCRYPTION_KEYS", Fernet.generate_key().decode())
    client = VKClient(SimpleNamespace(params={"api_version": "5.199"}, platform_type="vk"))
    calls = []

    async def provider(method, params):
        assert method == "groups.search" and params["count"] == 2
        query, offset = params["q"], params["offset"]
        calls.append((query, offset))
        items = {("а", 0): [1, 2], ("а", 2): [2, 3], ("а", 4): [], ("б", 0): [1]}[query, offset]
        return {"response": {"items": [{"id": number} for number in items]}}

    monkeypatch.setattr(client, "_search_token", AsyncMock(return_value="offline"))
    monkeypatch.setattr(client, "_make_request", provider)
    monkeypatch.setattr(population, "population_client", AsyncMock(return_value=client))
    cursor = {"seen": []}
    for attempt in range(2):
        row = SimpleNamespace(cursor_encrypted=_encode(cursor))
        batch = Batch(row, {"limits": dict.fromkeys(SEARCH_COUNTERS, 2)})
        batch.check = AsyncMock()
        token = current_batch.set(batch)
        try:
            discovery = population.preview_population(
                tenant_id=5, platform_key="vk", owner_user_id=3, kinds=["community"], queries=["а", "б"], limit=2
            )
            if not attempt:
                with pytest.raises(TaskStepUnavailable):
                    await discovery
                assert batch.reason == "more"
            else:
                result = await discovery
                assert not result["limited"] and [e["numeric_id"] for e in result["entities"]] == [-1, -2, -3]
            assert batch.counts["requests"] == 2 and batch.counts["scanned"] == 0
            cursor = batch.cursor
        finally:
            current_batch.reset(token)
    assert calls == [("а", 0), ("а", 2), ("а", 4), ("б", 0)]


def test_legacy_digest_and_analysis_both_count_as_model_steps():
    from types import SimpleNamespace

    from app.services.task_search_batches import _model_steps

    def plan(*operations):
        return SimpleNamespace(steps=[SimpleNamespace(operation=op) for op in operations])

    assert _model_steps(plan("social.collect")) == 0
    assert _model_steps(plan("social.collect", "social.digest")) == 1
    assert _model_steps(plan("social.collect", "social.analyze", "social.digest")) == 2
