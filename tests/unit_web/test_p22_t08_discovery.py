"""P22-T08: read-only discovery preview (source only, provider boundary faked)."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.collection import population
from app.web import task_surface

__source_only__ = True


class FakePermission:
    def __init__(self, granted):
        self.granted = set(granted)

    def __call__(self, _user, resource, _action):
        return resource in self.granted


class FakeRequest:
    def __init__(self):
        self.state = NS()


def _query_result(value):
    async def result(**_kwargs):
        return value

    return NS(filter=lambda **_kwargs: NS(first=AsyncMock(return_value=value)))


class FakeClient:
    """One provider double covering the three calls the preview makes."""

    def __init__(self, cities, users, groups):
        self.cities = cities
        self.users = users
        self.groups = groups
        self.calls = []

    async def get_cities(self, name, *, owner_user_id=None, count=5):
        self.calls.append(("cities", name, count))
        return self.cities

    async def search_users(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("users", query, city_id))
        return self.users

    async def search_groups(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("groups", query, city_id))
        return self.groups


def _platform(monkeypatch, client):
    monkeypatch.setattr("app.models.Platform.objects", _query_result(NS(platform_type="vk")))
    monkeypatch.setattr("app.services.social.factory.get_social_client", lambda _platform: client)


@pytest.mark.asyncio
async def test_preview_reports_city_ambiguity_and_shared_identity(monkeypatch):
    client = FakeClient(
        cities=[
            {"id": 43, "title": "Киров", "region": "Кировская область", "country": "Россия"},
            {"id": 44, "title": "Киров", "region": "Калужская область", "country": "Россия"},
        ],
        users=[{"id": 7, "first_name": "Анна", "last_name": "П.", "screen_name": "anna"}],
        groups=[{"id": 99, "name": "Дизайн", "screen_name": "design"}],
    )
    _platform(monkeypatch, client)
    result = await population.preview_population(
        tenant_id=1, platform_key="vk", queries=["дизайн"], kinds=["person", "community"], city_name="Киров"
    )
    assert result["city_ambiguous"] is True
    assert result["city_id"] == 43
    assert [city["title"] for city in result["cities"]] == ["Киров", "Киров"]
    assert {entity["kind"] for entity in result["entities"]} == {"person", "community"}
    assert all(call[2] == 43 for call in client.calls if call[0] in {"users", "groups"})


@pytest.mark.asyncio
async def test_preview_deduplicates_one_entity_found_by_two_phrases(monkeypatch):
    client = FakeClient(cities=[], users=[{"id": 7, "first_name": "Анна"}], groups=[])
    _platform(monkeypatch, client)
    result = await population.preview_population(
        tenant_id=1, platform_key="vk", queries=["анна", "анна п"], kinds=["person"]
    )
    assert len(result["entities"]) == 1
    assert result["city_id"] is None


@pytest.mark.asyncio
async def test_preview_fails_closed_when_the_city_does_not_exist(monkeypatch):
    _platform(monkeypatch, FakeClient(cities=[], users=[], groups=[]))
    with pytest.raises(population.PopulationError) as error:
        await population.preview_population(
            tenant_id=1, platform_key="vk", queries=["дизайн"], kinds=["person"], city_name="Нигде"
        )
    assert error.value.code == "population_city_unknown"


@pytest.mark.asyncio
async def test_preview_refuses_unknown_platform(monkeypatch):
    monkeypatch.setattr("app.models.Platform.objects", _query_result(None))
    with pytest.raises(population.PopulationError) as error:
        await population.preview_population(tenant_id=1, platform_key="vk", queries=["x"], kinds=["person"])
    assert error.value.code == "population_search_unsupported"


@pytest.mark.asyncio
async def test_route_projects_kinds_and_passes_the_city_id(monkeypatch):
    seen = {}

    async def fake_preview(**kwargs):
        seen.update(kwargs)
        return {"platform": "vk", "entities": [], "cities": [], "city_id": 43, "warnings": []}

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(population, "preview_population", fake_preview)
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 5)
    response = await task_surface.task_hub_discovery(
        FakeRequest(),
        queries="дизайн,\nремонт",
        kinds="people,communities",
        platform="vk",
        city="Киров",
        city_id=43,
        limit=7,
    )
    assert json.loads(response.body)["city_id"] == 43
    assert seen["queries"] == ["дизайн", "ремонт"]
    assert seen["kinds"] == ["community", "person"]
    assert seen["limit"] == 7 and seen["city_id"] == 43 and seen["tenant_id"] == 5


@pytest.mark.asyncio
async def test_route_requires_a_task_permission(monkeypatch):
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(set()))
    with pytest.raises(Exception) as error:
        await task_surface.task_hub_discovery(
            FakeRequest(), queries="x", kinds="people", platform="vk", city="", city_id=None, limit=5
        )
    assert getattr(error.value, "status_code", None) == 403


@pytest.mark.asyncio
async def test_route_reports_a_provider_refusal_with_its_code(monkeypatch):
    async def fake_preview(**_kwargs):
        raise population.PopulationError("population_auth_required", hint="Подключите ВКонтакте")

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(population, "preview_population", fake_preview)
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 5)
    response = await task_surface.task_hub_discovery(
        FakeRequest(), queries="x", kinds="people", platform="vk", city="", city_id=None, limit=5
    )
    assert response.status_code == 400
    assert json.loads(response.body)["code"] == "population_auth_required"
