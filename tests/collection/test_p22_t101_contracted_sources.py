"""Private, single-transaction source reads and reviewed deletions across physical DROP."""

import pytest
from sqlalchemy import select, text, update

from app.core.database import async_session_maker
from app.models import Source
from app.services.collection.schedule_sources import get_schedule_sources
from app.services.collection.source_delete_review import reviewed_source_delete
from app.services.collection.source_deletion import (
    SourceDeleteScopeError,
    current_source_reader_keys,
    delete_source,
    verified_source_contraction,
)
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect
from tests.shared.legacy_source_links import LegacySourceLinks, seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule, seed_legacy_mirror
from tests.shared.maintenance_storage import (
    contract_schedules,
    observed_schedule_imports,
    observed_sql,
    without_schedules,
)

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

_SEAL = "ALTER TABLE t12_drill.agent_task_sources ADD CONSTRAINT t101_no_links CHECK (false)"


async def test_physical_readers_and_reviewed_removal(drill, workspace, vk_sources):
    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic retained source reader"))
        await execution_plan_service.publish(task.id, task.version, _vk_collect(own))
        async with async_session_maker() as db:

            async def compare():
                keys = await current_source_reader_keys(db, tenant, [own, foreign])
                assert (await db.execute(select(keys))).all() == [(own, task.id)]
                blocked = await reviewed_source_delete(db, source_id=own, tenant_id=tenant)
                assert blocked.in_task_plan and blocked.plan_count == 1
                assert await reviewed_source_delete(db, source_id=foreign, tenant_id=tenant) is None

            await compare()
            point = await db.begin_nested()
            await db.execute(text(_SEAL))
            async with verified_source_contraction(db):
                await contract_schedules(db)
                await compare()
            with pytest.raises(SourceDeleteScopeError):
                await current_source_reader_keys(db, tenant, [own])
            await point.rollback()
            await compare()


async def test_confirmation_and_reversal(drill, workspace, vk_sources):
    source_id = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:

            async def review(token=None):
                return await reviewed_source_delete(db, tenant_id=tenant, source_id=source_id, confirmation=token)

            before = await review()
            point = await db.begin_nested()
            await db.execute(text(_SEAL))
            async with verified_source_contraction(db):
                await contract_schedules(db)
                assert (await review()).matches(before.sign())
                await db.execute(update(Source).where(Source.id == source_id).values(name="Changed synthetic source"))
                assert (await review(before.sign())).reason == "source_delete_review_required"
                fresh = await review()
                assert (await review(fresh.sign())).source_id == source_id
                assert await db.get(Source, source_id) is None
                await point.rollback()
                assert (await review()).matches(before.sign())
                # A fresh contraction in the same session cannot inherit the released proof.
                retry = await db.begin_nested()
                await contract_schedules(db)
                with pytest.raises(SourceDeleteScopeError):
                    await review(before.sign())
                assert await db.get(Source, source_id) is not None
                await retry.rollback()


@pytest.mark.parametrize("seal", [None, _SEAL + " NOT VALID", _SEAL.replace("false", "true")])
async def test_missing_or_wrong_link_seal_stops_before_drop(drill, workspace, seal):
    async with async_session_maker() as db:
        point = await db.begin_nested()
        if seal:
            await db.execute(text(seal))
        with pytest.raises(SourceDeleteScopeError):
            async with verified_source_contraction(db):
                pytest.fail("unverified links")
        await point.rollback()


async def test_owner_seal_cannot_be_removed_after_drop(drill, workspace, vk_sources):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            point = await db.begin_nested()
            await db.execute(text(_SEAL))
            async with verified_source_contraction(db):
                await contract_schedules(db)
                await db.execute(text("ALTER TABLE t12_drill.social_sources DROP CONSTRAINT t101_no_owner"))
                with pytest.raises(SourceDeleteScopeError):
                    await reviewed_source_delete(db, tenant_id=tenant, source_id=vk_sources[0])
            await point.rollback()


async def test_renaming_the_relations_is_not_a_physical_contraction(drill, workspace, vk_sources):
    async with async_session_maker() as db:
        point = await db.begin_nested()
        await db.execute(text(_SEAL))
        async with verified_source_contraction(db):
            await db.execute(
                text("ALTER TABLE t12_drill.social_sources ADD CONSTRAINT t101_no_owner CHECK (owner_task_id IS NULL)")
            )
            await db.execute(
                text(
                    "ALTER TABLE t12_drill.jobs ADD CONSTRAINT t101_jobs_without_schedules CHECK (agent_task_id IS NULL)"
                )
            )
            await db.execute(text("CREATE SCHEMA t101_renamed"))
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources SET SCHEMA t101_renamed"))
            await db.execute(text("ALTER TABLE t12_drill.agent_tasks SET SCHEMA t101_renamed"))
            with workspace.scope(), pytest.raises(SourceDeleteScopeError):
                await current_source_reader_keys(db, workspace.tenants[0].id, [vk_sources[0]])
        await point.rollback()


@pytest.mark.parametrize("physical", [False, True], ids=["parked", "dropped"])
async def test_retired_source_delete_never_resolves_historical_models(drill, workspace, vk_sources, physical):
    tenant = workspace.tenants[0].id
    source, foreign = vk_sources

    async def check(db):
        with observed_schedule_imports() as imports, observed_sql() as queries:
            assert await delete_source(db, source_id=foreign, tenant_id=tenant) is None
            preview = await reviewed_source_delete(db, source_id=source, tenant_id=tenant)
            assert preview.links == ()
            deleted = await reviewed_source_delete(db, source_id=source, tenant_id=tenant, confirmation=preview.sign())
            assert deleted.source_id == source
            assert await db.get(Source, source) is None
        assert imports == []
        assert not any(
            f"FROM t12_drill.{table}" in query for query in queries for table in ("agent_tasks", "agent_task_sources")
        )

    with workspace.scope():
        if physical:
            async with async_session_maker() as db:
                point = await db.begin_nested()
                await db.execute(text(_SEAL))
                async with verified_source_contraction(db):
                    await contract_schedules(db)
                    await check(db)
                await point.rollback()
        else:
            async with without_schedules(seal=True, sources=True):
                async with async_session_maker() as db:
                    await check(db)
                    await db.rollback()

        async with async_session_maker() as db:
            with observed_schedule_imports() as imports:
                assert (await reviewed_source_delete(db, source_id=source, tenant_id=tenant)).links == ()
                assert await db.get(Source, foreign) is not None
        assert imports


@pytest.mark.parametrize("field", ["source_id", "tenant_id"])
async def test_out_of_range_source_scope_stops_before_admission(drill, workspace, vk_sources, field):
    values = dict(tenant_id=workspace.tenants[0].id, source_id=vk_sources[0])
    values[field] = 2**31
    with workspace.scope(), observed_sql() as queries:
        async with async_session_maker() as db:
            with pytest.raises(ValueError, match="source_scope_invalid"):
                await delete_source(db, **values)
            assert queries == [] and not db.in_transaction()


async def test_paused_link_confirmation_covers_exact_siblings_and_minimal_locked_fields(drill, workspace, vk_sources):
    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        original = await Source.objects.get(id=source)
        siblings = [
            await Source.objects.create(
                name=f"Sibling {i}",
                external_id=str(i),
                platform_id=original.platform_id,
                source_type=original.source_type,
                params={},
                is_active=True,
            )
            for i in (102, 103)
        ]
        task = await create_legacy_schedule(
            name="Paused reader",
            job_type="collect",
            cron_expr="@once",
            is_active=False,
            payload={"queries": ["private test query"]},
        )
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, task.id, [source, siblings[0].id])
        async with async_session_maker() as db:
            with observed_sql() as queries:
                before = await reviewed_source_delete(db, source_id=source, tenant_id=tenant)
        assert before.links == ((task.id, source), (task.id, siblings[0].id))
        links = LegacySourceLinks()
        assert await links.set_sources(task.id, [source, siblings[1].id]) == 2
        async with async_session_maker() as db:
            stale = await reviewed_source_delete(db, source_id=source, tenant_id=tenant, confirmation=before.sign())
            assert stale.reason == "source_delete_review_required"
            fresh = await reviewed_source_delete(db, source_id=source, tenant_id=tenant)
            assert fresh.links == ((task.id, source), (task.id, siblings[1].id))
            assert (
                await reviewed_source_delete(db, source_id=source, tenant_id=tenant, confirmation=fresh.sign())
            ).source_id == source
            assert await get_schedule_sources(task.id, session=db) == [siblings[1].id]
            await db.rollback()
        assert await get_schedule_sources(task.id) == [source, siblings[1].id]
        locked = [q for q in queries if "FOR UPDATE" in q]
        source_lock = next(i for i, q in enumerate(locked) if "FROM t12_drill.social_sources " in q)
        task_lock = next(i for i, q in enumerate(locked) if "FROM t12_drill.agent_tasks " in q)
        links_lock = next(i for i, q in enumerate(locked) if "FROM t12_drill.agent_task_sources " in q)
        assert source_lock < task_lock < links_lock
        query = locked[task_lock]
        assert "ORDER BY t12_drill.agent_tasks.id" in query
        assert "agent_tasks.payload" not in query and "agent_tasks.trigger_config" not in query


async def test_source_hints_use_only_the_callers_verified_drop_and_restore(drill, workspace, vk_sources):
    from app.types import ActionType
    from app.web.sources import _source_hints

    own, foreign = vk_sources
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Synthetic reader"))
        await execution_plan_service.publish(task.id, task.version, _vk_collect(own))
        async with async_session_maker() as db:
            identity = await task_service.action_actor(db, ActionType.VIEW)
            source = await db.get(Source, own)
            other = await db.get(Source, foreign)

            async def read():
                return await _source_hints(db, [source], can_view_legacy=True, identity=identity, count_usage=True)

            with pytest.raises(SourceDeleteScopeError):
                await _source_hints(db, [source, other], can_view_legacy=True, identity=identity)
            point = await db.begin_nested()
            await db.execute(text(_SEAL))
            async with verified_source_contraction(db):
                await contract_schedules(db)
                with observed_schedule_imports(managers=True) as imports:
                    hints = await read()
                assert not imports and not hints.legacy and hints.owners == {}
                assert hints.usage == {own: 1} and set(hints.blockers) == {own}
            with pytest.raises(SourceDeleteScopeError):
                await read()
            await point.rollback()
            with observed_schedule_imports(managers=True) as restored:
                intact = await read()
            assert restored and intact.legacy
            assert (intact.usage, intact.blockers) == (hints.usage, hints.blockers)


async def test_owner_and_sibling_hints_follow_uncommitted_changes_and_rollback(drill, workspace, vk_sources):
    from app.types import ActionType, SourceType
    from app.web.sources import _source_hints

    own = vk_sources[0]
    with workspace.scope():
        task = await create_legacy_schedule(
            name="Scoped reader", job_type="collect", cron_expr="@once", is_active=False
        )
        async with async_session_maker() as db:
            identity = await task_service.action_actor(db, ActionType.VIEW)
            source = await db.get(Source, own)

            async def read(*rows):
                return await _source_hints(db, rows, can_view_legacy=True, identity=identity, count_usage=True)

            assert (await read(source)).usage == {}
            point = await db.begin_nested()
            lane = Source(
                tenant_id=source.tenant_id,
                platform_id=source.platform_id,
                source_type=SourceType.SEARCH,
                owner_task_id=task.id,
                name="Private query",
                external_id="scope-lane",
                is_active=True,
            )
            db.add(lane)
            await db.flush()
            await seed_source_links(db, task.id, [own])
            first = await read(source, lane)
            assert first.owners[task.id].name == task.name
            assert set(first.blockers) == {own} and first.usage == {own: 1, lane.id: 1}
            await seed_source_links(db, task.id, [lane.id])
            second = await read(source, lane)
            assert not second.blockers and second.usage == first.usage
            await point.rollback()
            assert (await read(source)).usage == {}
            # A stale owner pointer from a detached list must never authorize a different row.
            db.expunge(source)
            source.owner_task_id = task.id
            stale = await read(source)
            assert stale.owners == {} and "Не удалось проверить" in stale.blockers[own]


async def test_schedule_projections_require_the_callers_drop_witness(drill, workspace, vk_sources):
    from app.services.collection.source_deletion import source_schedule_readers

    own = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:

            async def read(detail):
                return await source_schedule_readers(db, tenant, own, source_is_active=True, with_readiness=detail)

            with pytest.raises(SourceDeleteScopeError):
                await source_schedule_readers(db, workspace.tenants[1].id, vk_sources[1], source_is_active=True)
            point = await db.begin_nested()
            await db.execute(text(_SEAL))
            async with verified_source_contraction(db):
                await contract_schedules(db)
                with observed_schedule_imports(managers=True) as imports:
                    assert await read(False) == await read(True) == []
                assert not imports
            with pytest.raises(SourceDeleteScopeError):
                await read(True)
            await point.rollback()
            with observed_schedule_imports(managers=True) as restored:
                assert await read(False) == await read(True) == []
            assert restored


async def test_schedule_selection_discovery_and_rollback(drill, workspace, vk_sources):
    from app.services.collection.source_deletion import source_schedule_readers
    from app.types import SourceType

    own = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            shared = await db.get(Source, own)
            shared.is_active = False
            reader = await create_legacy_schedule(session=db, name="Selected", job_type="collect", cron_expr="@once")
            await seed_source_links(db, reader.id, [own])

        async with async_session_maker() as db:

            async def ready():
                (row,) = await source_schedule_readers(db, tenant, own, source_is_active=False, with_readiness=True)
                assert row.id == reader.id and row.linked
                return row.effective_active

            assert not await ready()
            point = await db.begin_nested()
            sibling = Source(
                tenant_id=tenant,
                platform_id=shared.platform_id,
                source_type=SourceType.USER,
                name="Active sibling",
                external_id="sibling",
                is_active=True,
            )
            db.add(sibling)
            await db.flush()
            assert not await ready()
            await seed_source_links(db, reader.id, [sibling.id])
            assert await ready()
            await point.rollback()
            assert not await ready()

            for scope, collection, expected in (
                ("discovery", {"queries": ["q"]}, True),
                ("discovery", {"discovery": {"queries": ["q"], "people": True}}, True),
                ("discovery", {"discovery": {"queries": ["q"], "communities": True}}, True),
                ("discovery", {"discovery": {"queries": ["q"]}}, False),
                ("discovery", {"discovery": {"people": True}}, False),
                ("selected", {"queries": ["q"]}, False),
            ):
                point = await db.begin_nested()
                historical = await db.get(type(reader), reader.id)
                historical.payload = {"task_plan": {"source_scope": scope, "collection": collection}}
                await db.flush()
                assert await ready() is expected
                await point.rollback()
                assert not await ready()


@pytest.mark.parametrize("reader", ["identity", "delete", "readiness"])
@pytest.mark.parametrize("invalid", ["other", "float", "bypass", "bad_source"])
async def test_source_readers_reject_invalid_scope_before_storage(drill, workspace, vk_sources, reader, invalid):
    from app.core.tenant_context import tenant_scope
    from app.services.collection.source_deletion import source_delete_readers, source_schedule_readers

    tenant = workspace.tenants[0].id
    selected = {"other": workspace.tenants[1].id, "float": float(tenant)}.get(invalid, tenant)
    source = True if invalid == "bad_source" else vk_sources[0]
    with (
        tenant_scope(selected, bypass=invalid == "bypass"),
        observed_sql() as queries,
        observed_schedule_imports() as imports,
    ):
        async with async_session_maker() as db:
            with pytest.raises(SourceDeleteScopeError):
                if reader == "readiness":
                    await source_schedule_readers(db, tenant, source, source_is_active=True)
                elif reader == "delete":
                    await source_delete_readers(db, tenant, [source])
                else:
                    await current_source_reader_keys(db, tenant, [source])
            assert not db.in_transaction() and not queries and not imports


@pytest.mark.parametrize("custody", ["released", "canonical"])
async def test_unavailable_sibling_cannot_authorize_last_link_removal(drill, workspace, vk_sources, custody):
    from app.types import ActionType
    from app.web.sources import _source_hints
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane

    tenant, own = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        card = await task_service.create(CreateTask(title="New private owner"))
        async with async_session_maker() as db:
            task = await create_legacy_schedule(
                session=db, name="Paused selection", job_type="collect", cron_expr="@once", is_active=False
            )
            lane = await _lane(db, workspace, own, owner_task_id=task.id)
            await seed_source_links(db, task.id, [own, lane])
            source = await db.get(Source, own)
            identity = await task_service.action_actor(db, ActionType.VIEW)

            async def preview():
                return await reviewed_source_delete(db, source_id=own, tenant_id=tenant)

            before = await preview()
            point = await db.begin_nested()
            owner = card.id if custody == "canonical" else None
            if owner is not None:
                from sqlalchemy.exc import IntegrityError

                with pytest.raises(IntegrityError, match="source lane cannot be reassigned"):
                    async with db.begin_nested():
                        await db.execute(
                            update(Source).filter_by(id=lane).values(owner_task_id=None, owner_card_id=owner)
                        )
            await db.execute(update(Source).filter_by(id=lane).values(owner_task_id=None))
            if owner is not None:
                # Card ownership starts on a distinct lane. Neither private row belongs to the paused reader.
                lane = await _lane(db, workspace, own, external_id="canonical-lane", owner_card_id=owner)
                await seed_source_links(db, task.id, [lane])
            held = await db.get(Source, lane, populate_existing=True)
            assert held.lane_private and not held.is_active and held.owner_card_id == owner
            hints = await _source_hints(db, [source], can_view_legacy=True, identity=identity, count_usage=True)
            for token in (None, before.sign()):
                refusal = await reviewed_source_delete(db, source_id=own, tenant_id=tenant, confirmation=token)
                assert refusal.reason == "source_is_last_task_source"
                assert [t.task_id for t in refusal.last_source_tasks] == [task.id]
                assert await db.get(Source, own) is source
            assert set(hints.blockers) == {own} and hints.usage == {own: 1}
            await point.rollback()
            assert (await preview()).matches(before.sign())


async def test_readiness_and_history_exclude_another_schedules_private_lane(drill, workspace, vk_sources):
    from app.services.collection.source_deletion import source_schedule_readers
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane

    tenant, own = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        async with async_session_maker() as db:
            owner, other = [
                await create_legacy_schedule(session=db, name=name, job_type="collect", cron_expr="@once")
                for name in ("Actual owner", "Wrong reader")
            ]
            lane = await _lane(db, workspace, own, owner_task_id=owner.id)
            await seed_source_links(db, owner.id, [lane])
            await db.execute(update(Source).filter_by(id=own).values(is_active=False))
            # Reproduce a pre-guard link on the private drill, inside this rollback-only transaction.
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding"))
            await seed_source_links(db, other.id, [own, lane])
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources ENABLE TRIGGER guard_task_source_binding"))
            (row,) = await source_schedule_readers(db, tenant, own, source_is_active=False, with_readiness=True)
            assert row.id == other.id and not row.effective_active
            visible = await source_schedule_readers(db, tenant, lane, source_is_active=True)
            assert [entry.id for entry in visible] == [owner.id]
            await db.rollback()


async def test_negative_schedule_cannot_impersonate_a_canonical_reader(drill, workspace, vk_sources):
    from app.types import ActionType
    from app.web.sources import _source_hints
    from tests.shared.legacy_schedules import AgentTask

    tenant, source = workspace.tenants[0].id, vk_sources[0]
    with workspace.scope():
        card = await task_service.create(CreateTask(title="Unlinked card"))
        async with async_session_maker() as db:
            invalid = AgentTask(
                id=-card.id, tenant_id=tenant, name="Invalid reader", job_type="collect", cron_expr="@once"
            )
            db.add(invalid)
            await db.flush()
            await seed_source_links(db, invalid.id, [source])
            keys = await current_source_reader_keys(db, tenant, [source])
            assert (await db.execute(select(keys))).all() == []
            identity = await task_service.action_actor(db, ActionType.VIEW)
            hints = await _source_hints(
                db, [await db.get(Source, source)], can_view_legacy=True, identity=identity, count_usage=True
            )
            assert hints.usage == {} and "Не удалось проверить" in hints.blockers[source]
            assert invalid.name not in hints.blockers[source]
            with pytest.raises(SourceDeleteScopeError):
                await reviewed_source_delete(db, source_id=source, tenant_id=tenant)
            assert await db.get(Source, source) is not None


@pytest.mark.parametrize("change", ["released", "deleted", "malformed"])
async def test_source_detail_does_not_revive_a_stale_schedule_mapping(drill, workspace, vk_sources, change):
    from app.models.planner.legacy import AGENT_NAMESPACE, LegacyTaskId
    from app.types import ActionType
    from app.web.sources import _source_canonical_tasks, _source_hints
    from tests.jobs.test_p22_t96_lane_lifetime_db import _lane

    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db:
            task = await create_legacy_schedule(
                session=db, name="Private reader", job_type="collect", cron_expr="@once"
            )
            lane = await _lane(db, workspace, vk_sources[0], owner_task_id=task.id)
            await seed_source_links(db, task.id, [lane])
            card = await seed_legacy_mirror(db, task, owner_user_id=workspace.user.id)
            identity = await task_service.action_actor(db, ActionType.VIEW)

            async def visible():
                return [row["id"] for row in await _source_canonical_tasks(db, lane, identity)]

            assert await visible() == [card.id]
            point = await db.begin_nested()
            if change == "released":
                await db.execute(update(Source).filter_by(id=lane).values(owner_task_id=None))
            else:
                changed = await db.execute(
                    update(LegacyTaskId)
                    .filter_by(tenant_id=tenant, legacy_namespace=AGENT_NAMESPACE, legacy_id=task.id)
                    .values(details={"deleted": True if change == "deleted" else "false"})
                )
                assert changed.rowcount == 1
            assert await visible() == []
            # A hidden reader is still evidence against destructive cleanup.
            row = await db.get(Source, lane, populate_existing=True)
            hints = await _source_hints(db, [row], can_view_legacy=True, identity=identity, count_usage=True)
            assert lane in hints.blockers and hints.usage == {lane: 1}
            assert task.name not in hints.blockers[lane]
            if change == "released":
                with pytest.raises(SourceDeleteScopeError):
                    await reviewed_source_delete(db, source_id=lane, tenant_id=tenant)
            await point.rollback()
            assert await visible() == [card.id]
