"""Read-only lane plans and installed operator previews across retirement."""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from typer.testing import CliRunner

from app.core.database import async_session_maker
from app.models import Source
from app.models.scheduling.agent_task import agent_task_sources
from app.services.collection.lane_import import KIND_COMMUNITY, ResolvedTarget
from app.services.collection.lane_migration import LaneMigrationError, plan_lane_migration
from cli.main import app
from tests.shared.legacy_schedules import AgentTask
from tests.shared.maintenance_storage import without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)


def _task(**overrides) -> SimpleNamespace:
    """A task row as the planner sees it: identity, job type, payload, sources."""
    data = {
        "id": 7,
        "name": "Упоминания",
        "tenant_id": 3,
        "job_type": "collect",
        "payload": {},
        "sources": [],
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _source(
    source_id: int,
    *,
    platform: str = "vk",
    source_type: str = "search",
    external_id: str = "legacy",
    owner_task_id: int | None = None,
) -> SimpleNamespace:
    """A linked source row as the planner sees it."""
    return SimpleNamespace(
        id=source_id,
        platform=SimpleNamespace(platform_type=platform),
        source_type=source_type,
        external_id=external_id,
        owner_task_id=owner_task_id,
    )


def _plan(task, **overrides):
    """Plan a task with the CLI defaults."""
    options = {
        "queries": ["доставка"],
        "content_types": ["posts"],
        "limit": 1000,
        "city": None,
        "city_mode": "prefer",
        "date_from": None,
        "date_to": None,
        "retire_source_ids": [],
        "platform": "vk",
    }
    options.update(overrides)
    return plan_lane_migration(task, **options)


# --- planning (no database) ------------------------------------------------


def test_plan_builds_one_lane_per_query() -> None:
    plan = _plan(_task(), queries=["доставка", " Доставка ", "пицца"])

    assert [spec.query for spec in plan.lane_specs] == ["доставка", "пицца"]
    spec = plan.lane_specs[0]
    assert spec.platform == "vk"
    assert spec.name == "Поиск: доставка"
    assert spec.params == {"query": "доставка", "mode": "auto"}
    assert spec.owner_task_id == 7
    assert spec.source_type == "SEARCH"
    digest = hashlib.sha1("доставка".casefold().encode("utf-8")).hexdigest()[:10]
    assert spec.external_id == f"task-7-vk-query-{digest}"


def test_plan_stores_the_canonical_collection_block() -> None:
    plan = _plan(
        _task(),
        queries=["доставка", "пицца"],
        content_types=["posts", "comments"],
        limit=250,
        city="Киров",
        city_mode="prefer",
        date_from="2026-10-01",
        date_to="2026-10-20",
    )

    block = plan.collection_block
    assert block["version"] == 1
    assert block["content_types"] == ["posts", "comments"]
    assert block["limit"] == 250
    assert block["queries"] == ["доставка", "пицца"]
    assert block["city"] == {"name": "Киров", "mode": "prefer"}
    assert block["date_window"] == {"start": "2026-10-01", "end": "2026-10-20"}


def test_plan_keeps_the_settings_it_does_not_manage() -> None:
    task = _task(payload={"period": "week", "collection": {"comments": {"max_per_post": 5, "total": 40}}})

    plan = _plan(task)

    assert plan.collection_block["comments"] == {"max_per_post": 5, "total": 40}


def test_plan_refuses_to_retire_another_tasks_lane() -> None:
    task = _task(sources=[_source(11, owner_task_id=99)])

    with pytest.raises(LaneMigrationError, match="another task"):
        _plan(task, retire_source_ids=[11])


def test_plan_never_links_another_tasks_lane() -> None:
    task = _task(sources=[_source(11, owner_task_id=99), _source(12)])

    plan = _plan(task)

    assert plan.keep_source_ids == [12]


def test_plan_refuses_a_task_that_never_collects() -> None:
    with pytest.raises(LaneMigrationError, match="never collects"):
        _plan(_task(job_type="digest"))


def test_plan_refuses_an_empty_query_list() -> None:
    with pytest.raises(LaneMigrationError, match="at least one search phrase"):
        _plan(_task(), queries=[" ", ""])


def test_plan_infers_the_platform_from_the_linked_sources() -> None:
    plan = _plan(_task(sources=[_source(12, platform="vk")]), platform=None)

    assert plan.platform == "vk"
    assert any("inferred" in warning for warning in plan.warnings)


def test_plan_refuses_sources_that_disagree_on_the_platform() -> None:
    task = _task(sources=[_source(12, platform="vk"), _source(13, platform="telegram")])

    with pytest.raises(LaneMigrationError, match="several platforms"):
        _plan(task, platform=None)


def test_plan_refuses_an_unresolvable_platform() -> None:
    with pytest.raises(LaneMigrationError, match="--platform"):
        _plan(_task(), platform=None)


@pytest.mark.tenancy
@pytest.mark.parametrize("command", ["lanes", "import"])
async def test_installed_collection_preview_never_changes_links(workspace, drill, vk_sources, monkeypatch, command):
    own, foreign = workspace.tenants
    source, other = vk_sources
    resolver = AsyncMock(return_value=[ResolvedTarget("club113", KIND_COMMUNITY, "-113", -113, None, "Example")])
    monkeypatch.setattr("app.services.collection.lane_import.resolve_lane_targets", resolver)
    options = (
        ["--community", "club113"] if command == "import" else ["--query", "sample", "--retire-source", str(source)]
    )

    async def invoke(task_id, tenant, *extra):
        args = ["collection", command, str(task_id), "--tenant", str(tenant.id), *options, *extra]
        return await asyncio.to_thread(CliRunner().invoke, app, args)

    with workspace.scope():
        async with without_schedules(seal=True):
            result = await invoke(71, own)
            assert result.exit_code == 3 and "worktasks" in result.output, (result.output, result.exception)
        async with async_session_maker() as db, db.begin():
            task = AgentTask(
                tenant_id=own.id,
                name="Preview only",
                cron_expr="@once",
                job_type="collect",
                is_active=False,
                payload={},
            )
            db.add(task)
            await db.flush()
            await db.execute(agent_task_sources.insert().values(agent_task_id=task.id, source_id=source))
            if command == "lanes":
                from app.types import SourceType

                (await db.get(Source, source)).source_type = SourceType.SEARCH
        denied = await invoke(task.id, foreign)
        assert denied.exit_code == 1 and "another workspace" in denied.output
        assert task.name not in denied.output
        refused = await invoke(task.id, own, "--apply")
        assert refused.exit_code == 3 and f"resolve agent {task.id}" in refused.output
        resolver.assert_not_awaited()
        preview = await invoke(task.id, own)
        assert preview.exit_code == 0 and "nothing was written" in preview.output, (preview.output, preview.exception)
        assert ("Example" if command == "import" else "sample") in preview.output
        assert resolver.await_count == int(command == "import")
        async with async_session_maker() as db, db.begin():
            assert (await db.get(AgentTask, task.id)).payload == {}
            assert (await db.scalars(select(Source.id).where(Source.tenant_id == own.id))).all() == [source]
            assert (await db.get(Source, source)).is_active
            assert (
                await db.scalars(
                    select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == task.id)
                )
            ).all() == [source]
            with pytest.raises(IntegrityError, match="Invalid workspace task source binding"):
                async with db.begin_nested():
                    await db.execute(agent_task_sources.insert().values(agent_task_id=task.id, source_id=other))

        # Only the checked private clone may reproduce a damaged pre-constraint link.
        # The valid sibling must not hide it from either installed preview.
        async with async_session_maker() as db, db.begin():
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding"))
            await db.execute(agent_task_sources.insert().values(agent_task_id=task.id, source_id=other))
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources ENABLE TRIGGER guard_task_source_binding"))
        malformed = await invoke(task.id, own)
        assert malformed.exit_code == 1 and "not found" in malformed.output
        assert resolver.await_count == int(command == "import")


@pytest.mark.parametrize("owner_card_id", [None, 7])
@pytest.mark.parametrize("retire", [False, True])
def test_retained_private_link_never_becomes_a_shared_search(owner_card_id, retire):
    source = _source(11)
    source.lane_private = True
    source.owner_card_id = owner_card_id
    with pytest.raises(LaneMigrationError, match="private"):
        _plan(_task(sources=[source]), retire_source_ids=[11] if retire else [])
