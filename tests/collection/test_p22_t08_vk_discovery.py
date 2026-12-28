"""Canonical discovery uses the same admitted credential for search and public feeds."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.services.collection import population
from app.services.collection.task_vk_discovery import collect_vk_discovery
from app.services.social.vk_access import VKSelection
from app.services.social.vk_task_access import selected_task_access
from app.services.task_run_operations import StepOutput
from app.services.task_run_worker import TaskStepUnavailable
from app.types import SourceType

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", [VKSelection("api"), VKSelection("user", 3)])
async def test_discovery_uses_pinned_search_and_public_feeds(monkeypatch, pin):
    candidate_calls = []

    async def search_users(phrase, *, owner_user_id, city_id, count):
        bound = selected_task_access()
        assert bound.selection == pin
        assert bound.canonical_read
        assert (bound.tenant_id, bound.actor_id) == (2, owner_user_id)
        assert city_id == 5
        candidate_calls.append((phrase, count))
        return [{"id": 19}, {"id": 20}]

    client = SimpleNamespace(
        search_users=search_users,
        search_groups=AsyncMock(side_effect=RuntimeError("provider refused community search")),
        get_cities=AsyncMock(),
    )
    factory = AsyncMock(return_value=client)
    monkeypatch.setattr(population, "population_client", factory)
    source = SimpleNamespace(id=11, tenant_id=2, platform_id=27, platform="vk", name="Anchor")
    session = SimpleNamespace(scalar=AsyncMock(return_value=source))
    context = SimpleNamespace(tenant_id=2, principal_id=7, plan=SimpleNamespace(social_plan=None))
    step = SimpleNamespace(
        parameters={
            "collection": {
                "queries": ["Phrase"],
                "discovery": {
                    "queries": ["Phrase"],
                    "people": True,
                    "communities": True,
                    "city": {"name": "City", "id": 5},
                },
            }
        }
    )
    resource = SimpleNamespace(actor_id=context.principal_id, selection=SimpleNamespace(resource_id=11, vk_access=pin))
    public_reads = []

    async def read(_session, _context, _step, _inputs, resources, *, derived):
        assert resources == (resource,)
        feed, public_pin = derived(source)
        assert (feed.id, feed.tenant_id, public_pin) == (11, 2, pin)
        assert feed.last_checked is None
        public_reads.append((feed.source_type, feed.external_id, feed.params))
        if feed.external_id == "20":
            raise TaskStepUnavailable("social_collection_unavailable")
        ref = {"kind": "collected", "id": 17, "source_ids": [11]}
        return StepOutput([[11, 17]], 1, references=(ref,))

    result = await collect_vk_discovery(session, context, step, {}, (resource,), read=read)

    assert public_reads[-1] == (SourceType.SEARCH, "search", {"query": "Phrase"})
    assert result.output == [[11, 17]]
    assert result.count == 1
    coverage = {lane["lane"]: lane["status"] for lane in result.coverage}
    assert coverage == {
        "vk_person_search": "unavailable",
        "vk_community_search": "unavailable",
        "vk_post_search": "done",
    }
    client.get_cities.assert_not_awaited()
    if pin.mode == "user":
        assert public_reads[:2] == [(SourceType.USER, "19", {}), (SourceType.USER, "20", {})]
        assert len(candidate_calls) == 1
        assert candidate_calls[0][0] == "Phrase"
        assert factory.await_args_list == [call("vk"), call("vk")]
        client.search_groups.assert_awaited_once()
    else:
        assert len(public_reads) == 1
        assert not candidate_calls
        factory.assert_not_awaited()
        client.search_groups.assert_not_awaited()
