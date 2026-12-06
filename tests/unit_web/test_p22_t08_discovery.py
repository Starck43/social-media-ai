"""P22-T08: read-only discovery preview (source only, provider boundary faked)."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.collection import population
from app.web import task_editor, task_surface

__source_only__ = True


class FakePermission:
    def __init__(self, granted):
        self.granted = set(granted)

    def __call__(self, _user, resource, _action):
        return resource in self.granted


class FakeRequest:
    def __init__(self):
        self.state = NS()


def _platform(monkeypatch, client):
    async def result(**_kwargs):
        return NS(platform_type="vk")

    monkeypatch.setattr(
        "app.models.Platform.objects",
        NS(filter=lambda **_kwargs: NS(first=AsyncMock(return_value=NS(platform_type="vk")))),
    )
    monkeypatch.setattr("app.services.social.factory.get_social_client", lambda _platform: client)


class FakeClient:
    """One provider double covering the calls the preview makes."""

    def __init__(self, cities, users, groups):
        self.cities, self.users, self.groups, self.calls = cities, users, groups, []

    async def get_cities(self, name, *, owner_user_id=None, count=5):
        self.calls.append(("cities", name))
        return self.cities

    async def search_users(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("users", query, city_id))
        return self.users

    async def search_groups(self, query, *, owner_user_id=None, city_id=None, count=10):
        self.calls.append(("groups", query, city_id))
        return self.groups


KIROV = [
    {"id": 66, "title": "Киров", "region": "Кировская область", "country": "Россия"},
    {"id": 1919452, "title": "Киров", "region": "Калужская область", "country": "Россия"},
]


@pytest.mark.asyncio
async def test_preview_reports_city_ambiguity_and_shares_the_run_identity(monkeypatch):
    client = FakeClient(
        cities=KIROV,
        users=[{"id": 7, "first_name": "Анна", "screen_name": "anna"}],
        groups=[{"id": 99, "name": "Дизайн", "screen_name": "design"}],
    )
    _platform(monkeypatch, client)
    result = await population.preview_population(
        tenant_id=1, platform_key="vk", queries=["дизайн"], kinds=["person", "community"], city_name="Киров"
    )
    assert result["city_ambiguous"] is True
    assert result["city_id"] is None
    assert result["entities"] == []
    assert [city["id"] for city in result["cities"]] == [66, 1919452]

    selected = await population.preview_population(
        tenant_id=1, platform_key="vk", queries=["дизайн"], kinds=["person", "community"], city_name="Киров", city_id=66
    )
    assert selected["city_id"] == 66 and selected["city_ambiguous"] is False
    assert {entity["kind"] for entity in selected["entities"]} == {"person", "community"}
    assert all(call[2] == 66 for call in client.calls if call[0] in {"users", "groups"})


@pytest.mark.asyncio
async def test_preview_rejects_a_city_outside_this_search(monkeypatch):
    _platform(monkeypatch, FakeClient(cities=KIROV, users=[], groups=[]))
    with pytest.raises(population.PopulationError) as error:
        await population.preview_population(
            tenant_id=1, platform_key="vk", queries=["x"], kinds=["person"], city_name="Киров", city_id=7777
        )
    assert error.value.code == "population_city_invalid"


@pytest.mark.asyncio
async def test_preview_deduplicates_one_entity_found_by_two_phrases(monkeypatch):
    _platform(monkeypatch, FakeClient(cities=[], users=[{"id": 7, "first_name": "Анна"}], groups=[]))
    result = await population.preview_population(
        tenant_id=1, platform_key="vk", queries=["анна", "анна п"], kinds=["person"]
    )
    assert len(result["entities"]) == 1


@pytest.mark.asyncio
async def test_preview_fails_closed_when_the_city_does_not_exist(monkeypatch):
    _platform(monkeypatch, FakeClient(cities=[], users=[], groups=[]))
    with pytest.raises(population.PopulationError) as error:
        await population.preview_population(
            tenant_id=1, platform_key="vk", queries=["дизайн"], kinds=["person"], city_name="Нигде"
        )
    assert error.value.code == "population_city_unknown"


@pytest.mark.asyncio
async def test_preview_refuses_an_unconfigured_platform(monkeypatch):
    monkeypatch.setattr(
        "app.models.Platform.objects", NS(filter=lambda **_kwargs: NS(first=AsyncMock(return_value=None)))
    )
    with pytest.raises(population.PopulationError) as error:
        await population.preview_population(tenant_id=1, platform_key="vk", queries=["x"], kinds=["person"])
    assert error.value.code == "population_search_unsupported"


@pytest.mark.asyncio
async def test_route_requires_the_task_permission(monkeypatch):
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(set()))
    with pytest.raises(Exception) as error:
        await task_surface.task_hub_discovery(
            FakeRequest(), source_id=5, queries="дизайн", queries_match="any", city="", city_id=None
        )
    assert getattr(error.value, "status_code", None) == 403


@pytest.mark.asyncio
async def test_route_returns_the_editor_payload_and_hides_it_from_cache(monkeypatch):
    seen = {}

    async def fake_editor(source_id, text, match, city, city_id):
        seen.update(source_id=source_id, text=text, match=match, city=city, city_id=city_id)
        return {"entities": [], "cities": KIROV, "city_id": None, "city_ambiguous": True}

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(task_editor, "editor_discovery", fake_editor)
    response = await task_surface.task_hub_discovery(
        FakeRequest(), source_id=5, queries="дизайн", queries_match="all", city=" Киров ", city_id=None
    )
    assert json.loads(response.body)["city_ambiguous"] is True
    assert response.headers["cache-control"] == "no-store"
    assert seen == {"source_id": 5, "text": "дизайн", "match": "all", "city": "Киров", "city_id": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,status",
    [
        (population.PopulationError("population_auth_required", hint="Подключите VK"), 422),
        (ValueError("discovery_needs_phrases"), 422),
    ],
)
async def test_route_reports_refusals_with_their_code(monkeypatch, error, status):
    async def fake_editor(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(task_editor, "editor_discovery", fake_editor)
    response = await task_surface.task_hub_discovery(
        FakeRequest(), source_id=5, queries="x", queries_match="any", city="", city_id=None
    )
    assert response.status_code == status
    assert json.loads(response.body).get("hint")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_types", "expected_kinds"),
    [
        (["group"], ["community"]),
        (["public", "page", "event"], ["community"]),
        (["user"], ["person"]),
        (["user", "group"], None),
        (["search"], None),
        (None, None),
    ],
)
async def test_route_previews_only_the_selected_source_types(monkeypatch, source_types, expected_kinds):
    """A «Группа»-only task must not preview personal VK profiles."""
    seen = {}

    async def fake_editor(source_id, text, match, city, city_id, **kwargs):
        seen.update(kwargs)
        return {"entities": [], "cities": KIROV, "city_id": 66, "city_ambiguous": False}

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(task_editor, "editor_discovery", fake_editor)
    response = await task_surface.task_hub_discovery(
        FakeRequest(),
        source_id=None,
        queries="дизайн интерьера",
        queries_match="any",
        city="",
        city_id=None,
        source_types=source_types,
    )
    assert response.status_code == 200
    assert seen.get("kinds") == expected_kinds


@pytest.mark.asyncio
async def test_route_turns_a_foreign_source_into_403(monkeypatch):
    async def fake_editor(*_args, **_kwargs):
        raise PermissionError("source_view_required")

    monkeypatch.setattr(task_surface, "has_permission", FakePermission({"plannertask"}))
    monkeypatch.setattr(task_editor, "editor_discovery", fake_editor)
    with pytest.raises(Exception) as error:
        await task_surface.task_hub_discovery(
            FakeRequest(), source_id=5, queries="x", queries_match="any", city="", city_id=None
        )
    assert getattr(error.value, "status_code", None) == 403
