"""The bookmarked schedule surface is retired and cannot dispatch or read history."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException

from app.admin.setup import setup_admin
from app.admin.views import AgentTaskAdmin
from app.core.database import async_session_maker
from app.types import ActionType
from tests.shared.legacy_schedules import AgentTask

pytest_plugins = ("tests.jobs.test_p22_t12_system_schedules",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def view():
    admin = setup_admin(FastAPI())
    (registered,) = (item for item in admin._views if getattr(item, "identity", None) == "agent-task")
    assert type(registered) is AgentTaskAdmin
    return registered


@pytest.mark.parametrize("is_created", [False, True])
async def test_form_hook_refuses_before_preparing_a_schedule(view, is_created):
    data = {"job_type": "digest", "cron_expr": "@once", "payload": {}, "is_active": True}
    before = deepcopy(data)
    task = AgentTask(is_active=False)
    request = SimpleNamespace(session={})
    with pytest.raises(HTTPException) as caught:
        await view.on_model_change(data, task, is_created, request)
    assert (caught.value.status_code, caught.value.detail) == (403, "admin_legacy_task_write_disabled")
    assert data == before and task.next_run_at is None and task.is_active is False
    assert request.session == {}


async def test_no_legacy_fields_can_be_scaffolded(view):
    assert view.get_form_columns() == []
    with pytest.raises(HTTPException) as caught:
        await view.scaffold_form()
    assert (caught.value.status_code, caught.value.detail) == (403, "admin_legacy_task_write_disabled")


async def test_list_and_details_do_not_read_own_or_foreign_schedule(view, workspace):
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    async with async_session_maker() as session:
        rows = [
            AgentTask(tenant_id=t.id, name=f"history-{t.id}", job_type="digest", cron_expr="@once", is_active=False)
            for t in workspace.tenants
        ]
        session.add_all(rows)
        await session.flush()
        own, foreign = (row.id for row in rows)
        await session.commit()

    request = SimpleNamespace(query_params={}, path_params={"pk": str(own)})
    with (
        workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW)})),
        observed_schedule_imports(managers=True) as imports,
        observed_sql() as reads,
    ):
        assert (await view.list(request)).count == 0
        for pk in (own, foreign):
            request.path_params["pk"] = str(pk)
            assert await view.get_object_for_details(request) is None
    assert view.model is None and not imports and not reads


@pytest.mark.parametrize("key", [True, 0, -1, 2**31, "1"])
async def test_stale_bookmark_rejects_invalid_key_before_sql(view, workspace, key):
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    request = SimpleNamespace(
        state=SimpleNamespace(admin_user=SimpleNamespace(is_active=True, is_superuser=False)),
        session={},
        url_for=lambda name, **kw: "/admin/agent-task/list",
    )
    with workspace.scope(), observed_sql() as queries, observed_schedule_imports() as imports:
        response = await view._run_task_now(request, key)
    assert response.status_code == 303 and not request.session
    assert queries == [] and imports == []


async def test_retired_bookmark_enforces_the_action_grant_without_offering_a_button(view):
    from sqladmin.authorization import custom_action

    assert "run-now" not in view._custom_actions_in_list
    assert "run-now" not in view._custom_actions_in_detail
    assert "run-now" not in view._custom_actions_confirmation

    # Exercise SQLAdmin's actual authorization wrapper after the login layer.
    endpoint = view.run_now_action.__wrapped__
    grants = {(view.identity, "list"), (view.identity, "details")}
    request = SimpleNamespace(
        state=SimpleNamespace(sqladmin_grants=grants),
        url_for=lambda name, identity: f"/admin/{identity}/list",
    )
    with pytest.raises(HTTPException) as caught:
        await endpoint(view, request)
    assert caught.value.status_code == 403

    grants.add((view.identity, custom_action("run-now")))
    response = await endpoint(view, request)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/agent-task/list"


@pytest.mark.parametrize("path", ["list", "count", "details", "export", "bookmark", "inlines"])
async def test_registered_archive_survives_retirement_and_restoration(view, workspace, drill, path):
    from starlette.datastructures import URL

    from app.admin.inlines import related_inlines
    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope
    from app.models import Tenant
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql, without_schedules

    tenant = workspace.tenants[0]
    parent = next(item for item in view._admin_ref._views if getattr(item, "model", None) is Tenant)
    actor = SimpleNamespace(
        id=workspace.user.id,
        is_active=True,
        is_superuser=True,
        has_admin_access=lambda: True,
        has_perm_for=lambda model, action: model in {"tenant", "agenttask"} and action == ActionType.VIEW,
    )
    grants = {(item.identity, action) for item in (view, parent) for action in ("list", "details")}
    request = SimpleNamespace(
        state=SimpleNamespace(admin_user=actor, sqladmin_grants=grants),
        session={},
        url=URL("https://local.invalid/admin/tenant/details/1"),
        url_for=lambda name, **kw: "/admin/agent-task/list",
        path_params={"pk": "71"},
        query_params={"page": "9", "pageSize": "25"},
    )

    async def check(expected):
        if path == "list":
            page = await view.list(request)
            assert page.count == len(expected) and page.page == 1 and page.page_size == 25
            assert [row.id for row in page.rows] == expected
        elif path == "count":
            assert await view.count(request) == len(expected)
        elif path == "details":
            row = await view.get_object_for_details(request)
            assert ([row.id] if row else []) == expected
        elif path == "export":
            assert [row.id for row in await view.get_model_objects(request)] == expected
        elif path == "bookmark":
            response = await view._run_task_now(request, int(request.path_params["pk"]))
            assert response.status_code == 303
            assert bool(request.session.pop("admin_message", None)) == bool(expected)
        else:
            sections = await related_inlines(parent, tenant, request)
            rows = [
                row for section in sections if section["id"].startswith("inline-agent-task-") for row in section["rows"]
            ]
            assert [int(row[0]) for row in rows] == expected

    async def check_no_schedule_read():
        with observed_schedule_imports(managers=True) as imports, observed_sql() as reads:
            await check([])
        assert not imports and view.model is None
        if path != "inlines":
            assert not reads
        assert not any("agent_tasks" in sql or "agent_task_sources" in sql for sql in reads)

    with tenant_scope(tenant.id), permission_scope(actor):
        await check_no_schedule_read()
        for seal in (True, False):
            async with without_schedules(seal=seal):
                # This empty bookmark is intentionally independent of catalog
                # availability; other tests still verify the runtime fences.
                await check_no_schedule_read()
        async with async_session_maker() as db, db.begin():
            rows = [
                AgentTask(tenant_id=t.id, name=f"history-{t.id}", job_type="digest", cron_expr="@once", is_active=False)
                for t in workspace.tenants
            ]
            db.add_all(rows)
            await db.flush()
            own = rows[0].id
        request.path_params["pk"] = str(own)
        await check_no_schedule_read()


@pytest.mark.parametrize("pk", ["0", "-2", "2147483648", "4" * 5000, "not-an-id", "１２"])
async def test_malformed_history_links_cannot_reach_storage(view, pk):
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    with observed_schedule_imports() as imports, observed_sql() as queries:
        assert await view.get_object_for_details(SimpleNamespace(path_params={"pk": pk})) is None
    assert not queries and not imports


async def test_concurrent_bookmark_reads_are_empty_and_leave_no_mapper(view, workspace):
    import asyncio

    from app.core.permissions import permission_scope
    from app.core.tenant_context import tenant_scope

    async with async_session_maker() as db, db.begin():
        rows = [
            AgentTask(
                tenant_id=tenant.id, name=f"Scoped-{tenant.id}", job_type="digest", cron_expr="@once", is_active=False
            )
            for tenant in workspace.tenants
        ]
        db.add_all(rows)
        await db.flush()

    async def read(own, foreign):
        actor = SimpleNamespace(id=workspace.user.id, is_superuser=True, is_active=True, has_admin_access=lambda: True)
        request = SimpleNamespace(
            state=SimpleNamespace(admin_user=actor),
            query_params={"search": "Scoped-", "sortBy": "name", "sort": "desc"},
            path_params={"pk": str(own.id)},
        )
        with tenant_scope(own.tenant_id), permission_scope(actor):
            page = await view.list(request)
            assert page.count == await view.count(request) == 0 and page.rows == []
            assert await view.get_model_objects(request) == []
            assert await view.get_object_for_details(request) is None
            request.path_params["pk"] = str(foreign.id)
            assert await view.get_object_for_details(request) is None
            assert view.model is None

    await asyncio.gather(read(*rows), read(*reversed(rows)))


@pytest.mark.parametrize("tenant", [None, True, 0, 2**31])
async def test_history_requires_selected_workspace_before_storage(view, tenant):
    from app.core.tenant_context import TenantContextError, tenant_scope
    from tests.shared.maintenance_storage import observed_schedule_imports, observed_sql

    request = SimpleNamespace(query_params={}, path_params={"pk": "1"}, state=SimpleNamespace())
    with tenant_scope(tenant), observed_sql() as queries, observed_schedule_imports() as imports:
        for read in (view.list, view.count, view.get_model_objects, view.get_object_for_details):
            with pytest.raises(TenantContextError, match="Schedule history requires a selected workspace"):
                await read(request)
    assert queries == [] and imports == []
