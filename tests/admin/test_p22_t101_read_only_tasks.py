"""The registered schedule view must only read history, even for direct form callers."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException

from app.admin.setup import setup_admin
from app.admin.views import AgentTaskAdmin
from app.core.database import async_session_maker
from app.models import AgentTask
from app.types import ActionType

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
def view():
    admin = setup_admin(FastAPI())
    (registered,) = (item for item in admin._views if getattr(item, "model", None) is AgentTask)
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


async def test_list_and_details_show_only_selected_workspace_history(view, workspace):
    async with async_session_maker() as session:
        rows = [
            AgentTask(tenant_id=t.id, name=f"history-{t.id}", job_type="digest", cron_expr="@once", is_active=False)
            for t in workspace.tenants
        ]
        session.add_all(rows)
        await session.flush()
        own, foreign = (row.id for row in rows)
        await session.commit()

    with workspace.scope(grants=frozenset({("agenttask", ActionType.VIEW)})):
        async with async_session_maker() as session:
            visible = (await session.scalars(view.list_query(SimpleNamespace()))).unique().all()
            assert [row.id for row in visible] == [own]
            for pk, expected in ((own, [own]), (foreign, [])):
                query = view.details_query(SimpleNamespace(path_params={"pk": str(pk)}))
                assert [row.id for row in (await session.scalars(query)).unique()] == expected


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
