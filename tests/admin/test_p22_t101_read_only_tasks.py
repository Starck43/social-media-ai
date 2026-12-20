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
