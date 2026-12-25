"""Check source pages with real workspace grants, guard transactions and historical data."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text, update

from app.core.access_catalog import resource_for, workspace_grants
from app.core.database import async_engine, async_session_maker
from app.core.permissions import permission_scope
from app.models import Source, TenantUser, WorkspaceRole
from app.models.managers.tenant_manager import tenant_users
from app.services.collection.source_deletion import delete_source
from app.types import SourceType
from app.web.analytics import _analysis_readers
from app.web.perms import WebPerms
from app.web.sources import _source_detail_data, _sources_overview
from tests.shared.legacy_source_links import seed_source_links
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import observed_schedule_imports, without_schedules

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _request(workspace, *, legacy=True, other=False):
    tenant = workspace.tenants[0].id
    user = workspace.other_user if other else workspace.user
    memberships = await tenant_users.web_memberships(user.id)
    grants = await tenant_users.member_grants(next(row for row in memberships if row.tenant_id == tenant))
    if not legacy:
        grants = frozenset(pair for pair in grants if pair[0] != resource_for("agenttask").model_name)
    perms = WebPerms(user, memberships, tenant, grants)
    state = SimpleNamespace(tenant_id=tenant, web_perms=perms, web_user=user, tenant_users=memberships)
    return SimpleNamespace(state=state, query_params={})


@contextmanager
def _transactions():
    guards, reads = [], []

    def observe(connection, _cursor, sql, *_args):
        if "maintenance_legacy_fence" in sql:
            guards.append(connection.get_transaction())
        if "FROM t12_drill.agent_tasks" in sql or "FROM t12_drill.agent_task_sources" in sql:
            reads.append(connection.get_transaction())

    engine = async_engine.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        yield guards, reads
    finally:
        event.remove(engine, "before_cursor_execute", observe)


async def test_foreign_sibling_does_not_enable_deletion(drill, workspace, vk_sources):
    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        task = await create_legacy_schedule(
            name="Paused reader", job_type="collect", cron_expr="@once", is_active=False
        )
        # A damaged historical link cannot be created through the normal binding trigger.
        # Only the checked private drill may stage this fixture. Restore protection before commit.
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, task.id, [own])
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources DISABLE TRIGGER guard_task_source_binding"))
            await seed_source_links(db, task.id, [foreign])
            await db.execute(text("ALTER TABLE t12_drill.agent_task_sources ENABLE TRIGGER guard_task_source_binding"))
        async with async_session_maker() as db:
            refusal = await delete_source(db, source_id=own, tenant_id=tenant)
            assert refusal.reason == "source_is_last_task_source"
            assert [reader.task_id for reader in refusal.last_source_tasks] == [task.id]

        request = await _request(workspace)
        catalog = await _sources_overview(request, group_by_platform=True)
        detail = await _source_detail_data(request, own)
        assert catalog["source_task_counts"] == {own: 1}
        assert task.name in catalog["delete_blockers"][own]
        assert detail["delete_blocker"] == catalog["delete_blockers"][own]
        assert "единственный источник" in detail["delete_blocker"]


@pytest.mark.parametrize("surface", ["catalog", "detail", "analytics"])
async def test_source_pages_keep_reader_queries_in_guard_transaction(drill, workspace, vk_sources, surface):
    own = vk_sources[0]
    with workspace.scope():
        task = await create_legacy_schedule(name="Bound", job_type="collect", cron_expr="@once", is_active=False)
        fallback = await create_legacy_schedule(
            name="All active", job_type="collect", cron_expr="@once", is_active=True
        )
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, task.id, [own])
        request = await _request(workspace)
        with _transactions() as (guards, reads):
            if surface == "catalog":
                catalog = await _sources_overview(request, group_by_platform=True)
                assert task.name in catalog["delete_blockers"][own]
                assert catalog["source_task_counts"] == {own: 1}
            elif surface == "detail":
                detail = await _source_detail_data(request, own)
                assert [row["id"] for row in detail["schedules"]] == [task.id]
                assert detail["is_ready"], detail["readiness_hint"]
            else:
                rows, _, _ = await _analysis_readers(workspace.tenants[0].id, own, source_is_active=True, can_open=True)
                assert {row.id for row in rows} == {task.id, fallback.id}
        assert guards and reads and guards[0] is not None
        assert all(transaction is guards[0] for transaction in reads)


async def test_source_pages_hide_owner_without_historical_grant(drill, workspace, vk_sources):
    with workspace.scope():
        owner = await create_legacy_schedule(name="Undisclosed reader", job_type="collect", cron_expr="@once")
        source = await Source.objects.get(id=vk_sources[0])
        async with async_session_maker() as db, db.begin():
            lane = Source(
                tenant_id=source.tenant_id,
                platform_id=source.platform_id,
                name="Synthetic lane",
                source_type=SourceType.SEARCH,
                owner_task_id=owner.id,
                external_id="query",
                is_active=True,
            )
            db.add(lane)
            await db.flush()
        request = await _request(workspace, legacy=False)
        assert not request.state.web_perms.can("agenttask", "view")
        assert request.state.web_perms.can("plannertask", "view")
        overview = await _sources_overview(request, group_by_platform=True)
        detail = await _source_detail_data(request, lane.id)
        assert overview["lane_tasks"] == {} and overview["source_task_counts"] == {}
        assert detail["delete_blocker"] and owner.name not in detail["delete_blocker"]
        assert detail["delete_blocker"] == overview["delete_blockers"][lane.id]
        assert f"№{owner.id}" not in detail["delete_blocker"]


@pytest.mark.parametrize("surface", ["pages", "post"])
async def test_mapped_private_reader_is_not_named_to_another_member(drill, workspace, vk_sources, surface):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_application
    from app.models.planner.legacy import AGENT_NAMESPACE, LegacyTaskId
    from app.services.planner.canonical_tasks import CreateTask, task_service
    from tests.shared.web_session import session_cookie

    own = vk_sources[0]
    with workspace.scope():
        linked = await create_legacy_schedule(name="Private historical reader", job_type="collect", cron_expr="@once")
        task = await task_service.create(CreateTask(title="Private counterpart", visibility="private"))
        async with async_session_maker() as db, db.begin():
            await seed_source_links(db, linked.id, [own])
            # A manager can inspect schedules and delete sources but cannot open another user's private card.
            role = await db.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager"))
            await db.execute(
                update(TenantUser)
                .where(TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.other_user.id)
                .values(role_id=role)
            )
            db.add(
                LegacyTaskId(
                    tenant_id=workspace.tenants[0].id,
                    legacy_namespace=AGENT_NAMESPACE,
                    legacy_id=linked.id,
                    task_id=task.id,
                )
            )
        owner_page = await _sources_overview(await _request(workspace), group_by_platform=True)
        assert linked.name in owner_page["delete_blockers"][own]
        with permission_scope(workspace.other_user, member_grants=workspace_grants("manager")):
            request = await _request(workspace, other=True)
            assert request.state.web_perms.can("agenttask", "view")
            assert request.state.web_perms.can("source", "delete")
            if surface == "post":
                app = create_application()
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://testserver",
                    cookies={"session": session_cookie(workspace.other_user, workspace.tenants[0].id)},
                    follow_redirects=True,
                ) as client:
                    response = await client.post(
                        f"/sources/{own}/delete", data={"_csrf": app.state.csrf_manager.generate_token()}
                    )
                    assert response.status_code == 200 and response.url.path == f"/sources/{own}"
                    assert "Активных задач: 1" in response.text
                    assert linked.name not in response.text and f"№{linked.id}" not in response.text
                return
            overview = await _sources_overview(request, group_by_platform=True)
            detail = await _source_detail_data(request, own)
            assert not detail["schedules"] and not detail["canonical_tasks"]
            assert overview["delete_blockers"][own] == detail["delete_blocker"]
            assert linked.name not in detail["delete_blocker"] and f"№{linked.id}" not in detail["delete_blocker"]


async def test_parked_web_source_pages_never_resolve_historical_managers(drill, workspace, vk_sources):
    with workspace.scope():
        request = await _request(workspace)
        async with without_schedules(seal=True, sources=True):
            with observed_schedule_imports(managers=True) as imports:
                overview = await _sources_overview(request, group_by_platform=True)
                detail = await _source_detail_data(request, vk_sources[0])
            assert not overview["delete_blockers"] and not overview["lane_tasks"]
            assert not detail["schedules"] and not detail["delete_blocker"]
            assert imports == []
        with observed_schedule_imports(managers=True) as restored:
            await _source_detail_data(request, vk_sources[0])
        assert restored


async def test_reader_scope_order_and_explicit_membership(drill, workspace, vk_sources):
    from tests.jobs.test_p22_t12_system_schedules import NOW
    from tests.shared.maintenance_storage import observed_sql

    own, foreign = vk_sources
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():

            async def create(name, kind="collect", *, active=True):
                return await create_legacy_schedule(
                    session=db, name=name, job_type=kind, cron_expr="@once", is_active=active, created_at=NOW
                )

            paused = await create("Paused", active=False)
            default = await create("Default", "analyze")
            explicit = await create("Explicit", "analyze")
            exclude = await create("Workspace job", "learn")
            for task in (paused, explicit, exclude):
                await seed_source_links(db, task.id, [own])

        async def read(active):
            return await _analysis_readers(tenant, own, source_is_active=active, can_open=False)

        with observed_sql() as queries:
            rows, aliases, titles = await read(True)
        assert not aliases and not titles
        assert [row.id for row in rows] == [explicit.id, default.id, paused.id]
        assert [row.id for row in (await read(False))[0]] == [explicit.id, paused.id]
        detail = await _source_detail_data(await _request(workspace), own)
        assert [(item["id"], item["effective_active"]) for item in detail["schedules"]] == [
            (explicit.id, True),
            (paused.id, False),
        ]
        assert await _analysis_readers(tenant, foreign, source_is_active=True, can_open=False) == ([], {}, {})
        assert [(row.name, row.linked) for row in rows] == [("Explicit", True), ("Default", False), ("Paused", True)]
        schedules = [q for q in queries if "FROM t12_drill.agent_tasks" in q]
        assert len(schedules) == 1
        assert all(column not in schedules[0] for column in ("payload", "cron_expr", "next_run_at", "trigger_config"))


async def test_default_does_not_claim_private_lane_or_stale_active_source(drill, workspace, vk_sources):
    own = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        owner = await create_legacy_schedule(name="Lane owner", job_type="collect", cron_expr="@once")
        await create_legacy_schedule(name="Default", job_type="collect", cron_expr="@once")
        async with async_session_maker() as db, db.begin():
            shared = await db.get(Source, own)
            shared.is_active = False
            lane = Source(
                tenant_id=tenant,
                platform_id=shared.platform_id,
                name="Private",
                source_type=SourceType.SEARCH,
                owner_task_id=owner.id,
                external_id="private",
                is_active=True,
            )
            db.add(lane)
            await db.flush()
            await seed_source_links(db, owner.id, [lane.id])
        rows, _, _ = await _analysis_readers(tenant, lane.id, source_is_active=True, can_open=False)
        assert [row.id for row in rows] == [owner.id]
        assert await _analysis_readers(tenant, own, source_is_active=True, can_open=False) == ([], {}, {})


async def test_detail_reads_schedule_state_without_loading_schedule_graph(drill, workspace, vk_sources):
    from app.models import AgentScenario
    from tests.shared.maintenance_storage import observed_sql

    own = vk_sources[0]
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            scenario = AgentScenario(tenant_id=tenant, name="Disabled scenario", is_active=False)
            db.add(scenario)
            await db.flush()
            bound = await create_legacy_schedule(
                session=db, name="Bound", job_type="analyze", cron_expr="0 6 * * *", agent_scenario_id=scenario.id
            )
            await seed_source_links(db, bound.id, [own])
        request = await _request(workspace)
        with observed_sql() as queries, observed_schedule_imports(managers=True) as imports:
            detail = await _source_detail_data(request, own)
        (row,) = detail["schedules"]
        assert row["id"] == bound.id and row["is_active"] and not row["effective_active"]
        assert row["next_run_label"] == "не запланирован"
        assert not detail["is_ready"] and "сценарий" in detail["readiness_hint"]
        assert "app.models.managers.agent_task_manager" not in imports
        assert not any("agent_tasks.trigger_config" in sql or "agent_scenarios.base_prompt" in sql for sql in queries)
