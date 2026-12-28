"""Population discovery and canonical VK search on the current installation.

Unit cases retain the read-only intent planner's matching, city and error
contracts. The database cases exercise editor preview and an admitted run
through the dispatcher. Discovered walls are transient reads. Their posts
belong to the authorized search source bound to the task revision.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from starlette.datastructures import FormData

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.jobs import dispatcher
from app.models import CollectedItem, Source
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskPlanBinding, TaskRun
from app.models.planner.task_run import TaskSearchBatch
from app.services.collection.intent import CollectionIntent, parse_collection_intent
from app.services.collection.population import PopulationError, resolve_population
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.social.base import BaseClient
from app.services.task_run_admission import task_run_service
from app.types import SourceType
from app.web.task_editor import editor_discovery, social_plan

pytest_plugins = ("tests.jobs.test_p22_t167_vk_phrase_db",)

# --- shared fakes (no database) ----------------------------------------------


def _intent(**discovery_overrides: Any) -> CollectionIntent:
    discovery: dict[str, Any] = {
        "people": True,
        "communities": True,
        "queries": ["дизайн интерьера"],
    }
    discovery.update(discovery_overrides)
    return parse_collection_intent({"collection": {"discovery": discovery}})


def _task(*, task_id: int = 7, tenant_id: int = 3, sources: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=task_id, tenant_id=tenant_id, name="Поиск популяции", sources=list(sources or []))


def _group_row(number: int, name: str = "Древиз", screen_name: str | None = None) -> dict:
    row = {"external_id": str(-abs(number)), "name": name}
    if screen_name:
        row["screen_name"] = screen_name
    return row


def _user_row(number: int, name: str = "Иван Иванов") -> dict:
    return {"external_id": str(number), "name": name}


def _client(*, groups: list | None = None, users: list | None = None, cities: list | None = None):
    return SimpleNamespace(
        search_groups=AsyncMock(return_value=list(groups or [])),
        search_users=AsyncMock(return_value=list(users or [])),
        get_cities=AsyncMock(return_value=list(cities or [])),
    )


def _patch_provider(monkeypatch: pytest.MonkeyPatch, client, *, platform_key: str = "vk") -> Mock:
    """The platform row and the client factory, as the runtime sees them."""
    from app.models import Platform
    from app.services.social import factory
    from app.services.social import owner as owner_module

    row = SimpleNamespace(id=1, platform_type=platform_key, params={"api_version": "5.199"})
    platform_filter = Mock(return_value=SimpleNamespace(first=AsyncMock(return_value=row)))
    monkeypatch.setattr(Platform, "objects", SimpleNamespace(filter=platform_filter), raising=False)

    async def _no_owner(source):
        return None

    monkeypatch.setattr(factory, "get_social_client", lambda platform: client)
    monkeypatch.setattr(owner_module, "resolve_source_owner", _no_owner)
    return platform_filter


def _patch_workspace_sources(monkeypatch: pytest.MonkeyPatch, rows=()) -> None:
    from app.models import Source

    async def _read():
        return list(rows)

    manager = SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(select_related=lambda *_args: _read()))
    monkeypatch.setattr(Source, "objects", manager, raising=False)


def _source_row(source_id: int, external_id: str, owner_task_id: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=source_id,
        platform=SimpleNamespace(platform_type="vk"),
        source_type="GROUP",
        external_id=external_id,
        owner_task_id=owner_task_id,
    )


async def _resolve(task, intent, *, platform: str = "vk"):
    return await resolve_population(task=task, intent=intent, platform=platform, dry_run=True, job_id=None)


# --- phrase combination (no database) ----------------------------------------


def _two_phrase_client() -> SimpleNamespace:
    client = _client()

    async def _groups(query, **kwargs):
        if query == "дизайн интерьера":
            return [_group_row(101), _group_row(102)]
        if query == "дизайнеры":
            return [_group_row(102), _group_row(103)]
        raise AssertionError(f"unexpected query {query!r}")

    client.search_groups.side_effect = _groups
    return client


async def test_any_mode_unions_the_per_phrase_results(monkeypatch) -> None:
    client = _two_phrase_client()
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch)

    result = await _resolve(
        _task(),
        _intent(people=False, communities=True, queries=("дизайн интерьера", "дизайнеры"), queries_match="any"),
    )

    assert result.ran is True
    assert [entity.numeric_id for entity in result.entities] == [-101, -102, -103]
    assert [(phrase.communities, phrase.people) for phrase in result.per_phrase] == [(2, 0), (2, 0)]
    assert [entity.numeric_id for entity in result.would_create] == [-101, -102, -103]
    assert result.created_source_ids == () and result.reused_source_ids == ()
    client.search_users.assert_not_awaited()


async def test_all_mode_intersects_the_per_phrase_results_by_id(monkeypatch) -> None:
    client = _two_phrase_client()
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch)

    result = await _resolve(
        _task(),
        _intent(people=False, communities=True, queries=("дизайн интерьера", "дизайнеры"), queries_match="all"),
    )

    assert [entity.numeric_id for entity in result.entities] == [-102]
    assert [entity.numeric_id for entity in result.would_create] == [-102]


async def test_existing_workspace_source_is_reused_not_retyped(monkeypatch) -> None:
    client = _client(groups=[_group_row(101, screen_name="dreviz2000"), _group_row(102)])
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch, rows=[_source_row(11, "-101")])

    result = await _resolve(_task(), _intent(people=False, communities=True))

    assert [entity.numeric_id for entity in result.would_create] == [
        -102
    ], "the workspace row holding the identity is reused as-is, never recreated"
    assert result.warnings == ()


# --- no-op and city scoping (no database) ------------------------------------


async def test_empty_discovery_is_a_noop_without_provider_calls(monkeypatch) -> None:
    client = _client()
    platform_filter = _patch_provider(monkeypatch, client)

    plain = await _resolve(_task(), parse_collection_intent({}))
    queries_only = await _resolve(_task(), _intent(people=False, communities=False))

    assert plain.ran is False and plain.entities == ()
    assert queries_only.ran is False and queries_only.entities == ()
    client.search_groups.assert_not_awaited()
    client.search_users.assert_not_awaited()
    client.get_cities.assert_not_awaited()
    assert platform_filter.call_count == 0, "a no-op never reaches the provider"


async def test_declared_city_id_reaches_the_search_call(monkeypatch) -> None:
    client = _client(groups=[_group_row(101)])
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch)

    await _resolve(_task(), _intent(people=False, communities=True, city={"name": "Киров", "id": 47}))

    client.get_cities.assert_not_awaited()
    client.search_groups.assert_awaited_once_with("дизайн интерьера", owner_user_id=None, city_id=47, count=100)


async def test_a_bare_city_name_is_resolved_once(monkeypatch) -> None:
    client = _client(groups=[_group_row(101)], cities=[{"id": 47, "title": "Киров"}])
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch)

    result = await _resolve(_task(), _intent(people=False, communities=True, city={"name": "Киров"}))

    client.get_cities.assert_awaited_once_with("Киров", owner_user_id=None, count=10)
    client.search_groups.assert_awaited_once_with("дизайн интерьера", owner_user_id=None, city_id=47, count=100)
    assert result.city_id == 47 and result.city_name == "Киров"


async def test_ambiguous_city_stops_before_lane_discovery(monkeypatch) -> None:
    client = _client(cities=[{"id": 47, "title": "Киров"}, {"id": 48, "title": "Киров"}])
    _patch_provider(monkeypatch, client)

    with pytest.raises(PopulationError) as exc:
        await _resolve(_task(), _intent(people=False, communities=True, city={"name": "Киров"}))

    assert exc.value.code == "population_city_ambiguous"
    client.search_groups.assert_not_awaited()
    client.search_users.assert_not_awaited()


async def test_an_unresolvable_city_is_reported_not_searched(monkeypatch) -> None:
    client = _client(cities=[])
    _patch_provider(monkeypatch, client)

    with pytest.raises(PopulationError) as exc:
        await _resolve(_task(), _intent(people=False, communities=True, city={"name": "Нигдеград"}))

    assert exc.value.code == "population_city_unknown"
    assert exc.value.hint, "the operator gets a bounded reason"
    client.search_groups.assert_not_awaited()
    client.search_users.assert_not_awaited()


# --- blocked searches stay named (no database) --------------------------------


async def test_a_vk_error_becomes_a_named_code_with_a_bounded_hint(monkeypatch) -> None:
    client = _client()
    client.search_groups.side_effect = RuntimeError(
        "Ошибка API (1051): This method is disabled for your application type"
    )
    _patch_provider(monkeypatch, client)

    with pytest.raises(PopulationError) as exc:
        await _resolve(_task(), _intent(people=False, communities=True))

    error = exc.value
    assert error.code == "api_1051"
    assert error.query == "дизайн интерьера"
    assert error.hint, "the operator gets a bounded reason"
    assert "application type" not in error.hint, "raw provider text never reaches the report"


async def test_a_missing_token_is_reported_not_swallowed(monkeypatch) -> None:
    from app.services.social.credentials import AuthorizationRequired

    client = _client()
    client.search_groups.side_effect = AuthorizationRequired(
        "Для поиска по ВКонтакте нужен личный токен", platform="vk"
    )
    _patch_provider(monkeypatch, client)

    with pytest.raises(PopulationError) as exc:
        await _resolve(_task(), _intent(people=False, communities=True))

    assert exc.value.code == "population_auth_required"


async def test_a_provider_that_cannot_search_is_not_called(monkeypatch) -> None:
    client = _client()

    with pytest.raises(PopulationError) as exc:
        await _resolve(_task(), _intent(), platform="max")

    assert exc.value.code == "population_search_unsupported"
    client.search_groups.assert_not_awaited()
    client.search_users.assert_not_awaited()
    client.get_cities.assert_not_awaited()


async def test_a_dry_run_reports_what_would_be_created(monkeypatch) -> None:
    client = _client(groups=[_group_row(101), _group_row(102)], users=[_user_row(501)])
    _patch_provider(monkeypatch, client)
    _patch_workspace_sources(monkeypatch)

    result = await _resolve(_task(), _intent())

    assert result.dry_run and result.ran
    assert len(result.entities) == 3
    assert {(entity.kind, entity.numeric_id) for entity in result.would_create} == {
        ("community", -101),
        ("community", -102),
        ("person", 501),
    }
    assert result.created_source_ids == () and result.reused_source_ids == ()
    assert result.linked_source_ids == ()


# --- canonical search against PostgreSQL -------------------------------------


@pytest.fixture
async def directory(phrase, monkeypatch):
    """Reuse the isolated editor fixture and replace only the VK HTTP responses."""
    phrase.anchor = phrase.plan["bindings"][0]["resource_id"]
    phrase.blocked = False

    async def vk_http(_client, method, params, **kwargs):
        assert params["access_token"] == "test-access-1" and kwargs["form_data"]
        phrase.calls.append(method)
        if method in {"newsfeed.search", "users.search", "groups.search"}:
            assert params["q"] == "ремонт" and params["offset"] == 0
            if method == "newsfeed.search":
                return {"response": {"items": [], "count": 0, "total_count": 0}}
            if phrase.blocked:
                return {"error": {"error_code": 1051, "error_msg": "private provider detail"}}
            if method == "users.search":
                items = [{"id": 12345, "first_name": "Иван"}]
            else:
                items = [{"id": 113075242, "name": "Древиз"}, {"id": 999, "name": "Киров"}]
            return {"response": {"items": items, "count": len(items)}}
        if method == "users.get":
            assert params["user_ids"] == "12345"
            return {"response": [{"id": 12345, "is_closed": False}]}
        if method == "groups.getById":
            group_id = int(params["group_id"])
            assert group_id in {113075242, 999}
            return {"response": {"groups": [{"id": group_id, "is_closed": 0}]}}
        assert method == "wall.get"
        owner = int(params["owner_id"])
        assert owner in {12345, -113075242, -999}
        post = {"id": 1, "owner_id": owner, "date": params["end_time"] - 1, "text": f"ремонт {owner}"}
        return {"response": {"items": [post], "count": 1}}

    monkeypatch.setattr(BaseClient, "_make_request", vk_http)
    return phrase


async def _run(case, key, *, expected="done"):
    with case.scope():
        run = await task_run_service.admit_manual(case.task, expected_revision=case.ref.revision, request_key=key)
    with tenant_scope(case.tenant):
        claim = await JobManager.claim_job(run.job_id)
        assert claim is not None
        assert (await dispatcher._execute_claimed(claim))["status"] == expected, case.calls
    return run.run_id


async def _storage(case):
    async with async_session_maker() as db:
        sources = (await db.scalars(select(Source).where(Source.tenant_id == case.tenant))).all()
        assert {s.id for s in sources} == {case.source, case.anchor}
        anchor = await db.get(Source, case.anchor)
        assert anchor.source_type == SourceType.SEARCH
        assert anchor.external_id == f"discovery:{case.owner}:{case.task}"
        assert anchor.owner_user_id == case.owner and anchor.is_active
        assert anchor.owner_task_id is None and anchor.owner_card_id is None and not anchor.lane_private
        assert "query" not in anchor.params
        bindings = await db.scalars(
            select(TaskPlanBinding.source_id).where(
                TaskPlanBinding.tenant_id == case.tenant,
                TaskPlanBinding.task_id == case.task,
                TaskPlanBinding.revision == case.ref.revision,
            )
        )
        assert bindings.all() == [case.anchor]
        items = await db.scalars(select(CollectedItem).where(CollectedItem.tenant_id == case.tenant))
        return sorted((row.source_id, row.external_id, row.id) for row in items)


@pytest.mark.tenancy
@pytest.mark.parametrize("phrase", [False], indirect=True)
class TestCanonicalPopulation:
    async def test_discovered_walls_store_posts_under_the_bound_search_source(self, directory):
        await _run(directory, "first")
        assert directory.calls == [
            "newsfeed.search",
            "users.search",
            "users.get",
            "wall.get",
            "groups.search",
            "groups.getById",
            "wall.get",
            "groups.getById",
            "wall.get",
        ]
        items = await _storage(directory)
        assert [(source, post) for source, post, _ in items] == [
            (directory.anchor, "-113075242_1"),
            (directory.anchor, "-999_1"),
            (directory.anchor, "12345_1"),
        ]

    async def test_second_run_reuses_anchor_and_items_without_duplicates(self, directory):
        first = await _run(directory, "first")
        original = await _storage(directory)
        assert len(original) == 3
        second = await _run(directory, "second")
        assert first != second and directory.calls.count("wall.get") == 6
        assert await _storage(directory) == original

    async def test_foreign_sources_and_reserved_ownership_are_refused(self, directory, vk_sources):
        with directory.scope():
            with pytest.raises(PermissionError, match="source_view_required"):
                await editor_discovery(vk_sources[1], "ремонт", "any", "", None)
            other = await task_service.create(CreateTask(title="Other discovery task"))
            with pytest.raises(PermissionError, match="source_lane_ownership_reserved"):
                await Source.objects.update_by_id(directory.anchor, owner_task_id=other.id)
            # Even in the same workspace a search anchor cannot be selected as
            # an ordinary wall by another task.
            form = FormData({"platform": "vk", "source_ids": str(directory.anchor), "queries": "ремонт"})
            async with async_session_maker() as db, db.begin():
                with pytest.raises(ValueError, match="resource_unavailable"):
                    await social_plan(db, (directory.tenant, directory.owner, "owner"), form, task_id=other.id)
        assert directory.calls == []
        assert await _storage(directory) == []

    async def test_preview_reports_all_matches_without_creating_lanes_or_runs(self, directory):
        with directory.scope():
            result = await editor_discovery(directory.source, "ремонт", "any", "", None)
        assert not result["limited"]
        assert {(item["kind"], item["numeric_id"]) for item in result["entities"]} == {
            ("person", 12345),
            ("community", -113075242),
            ("community", -999),
        }
        assert sorted(directory.calls) == ["groups.search", "users.search"]
        assert await _storage(directory) == []
        async with async_session_maker() as db:
            assert await db.scalar(select(TaskRun.id).where(TaskRun.task_id == directory.task)) is None

    async def test_success_and_blocked_search_have_separate_run_evidence(self, directory):
        first = await _run(directory, "first")
        directory.blocked = True
        with directory.scope(), pytest.raises(PopulationError) as exc:
            await editor_discovery(directory.source, "ремонт", "any", "", None)
        assert exc.value.code == "api_1051" and "private provider detail" not in exc.value.hint
        second = await _run(directory, "second", expected="failed")
        assert directory.calls[-2:] == ["newsfeed.search", "users.search"]
        async with async_session_maker() as db:
            runs = await db.scalars(select(TaskRun).where(TaskRun.task_id == directory.task).order_by(TaskRun.id))
            success, failed = runs.all()
            assert (success.id, success.status, failed.id, failed.status) == (first, "done", second, "failed")
            collect = success.result["steps"]["collect"]
            assert collect["count"] == 3 and success.result["coverage"] == "complete"
            assert {
                r["lane"]: (r["source_id"], r["count"], r["status"], r["limited"])
                for r in collect["sources"]
                if r.get("lane") in {"vk_person_search", "vk_community_search"}
            } == {
                "vk_person_search": (directory.anchor, 1, "done", False),
                "vk_community_search": (directory.anchor, 2, "done", False),
            }
            complete = await db.get(TaskSearchBatch, first)
            assert complete.status == "complete"
            assert complete.snapshot["counts"]["saved"] == complete.snapshot["counts"]["scanned"] == 3
            assert complete.snapshot["counts"]["requests"] == 9 <= complete.snapshot["budget"]["limits"]["requests"]
            assert failed.result["code"] == "task_step_unavailable"
            assert "private provider detail" not in str(failed.result)
            blocked = await db.get(TaskSearchBatch, second)
            assert blocked.status == "failure" and blocked.snapshot["counts"]["saved"] == 0
