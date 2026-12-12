"""Generic admin CRUD cannot bypass the task command services or cascade-delete sources (P22-T09)."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.exceptions import HTTPException

from app.admin.setup import setup_admin
from app.admin.view_modules.operations import AgentTaskAdmin
from app.admin.view_modules.sources import PlatformAdmin, SourceAdmin
from app.models.integrations.authorization import WorkspaceAuthorizationGrant
from app.models.integrations.connection import WorkspaceConnection
from app.models.planner.canonical_task import Task
from app.models.planner.execution_plan import TaskPlanBinding, TaskPlanRevision
from app.models.planner.task_decision import TaskDecision

CANONICAL = {Task, TaskPlanRevision, TaskPlanBinding, TaskDecision, WorkspaceConnection, WorkspaceAuthorizationGrant}


def test_no_generic_model_view_manages_a_canonical_or_grant_model():
    admin = setup_admin(FastAPI())
    models = {getattr(view, "model", None) for view in admin._views}
    assert not models & CANONICAL


def test_legacy_agent_task_view_is_read_only():
    assert (AgentTaskAdmin.can_create, AgentTaskAdmin.can_edit, AgentTaskAdmin.can_delete) == (False,) * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("view", "method", "args", "detail"),
    [
        (AgentTaskAdmin, "insert_model", ({},), "admin_legacy_task_write_disabled"),
        (AgentTaskAdmin, "update_model", ("1", {}), "admin_legacy_task_write_disabled"),
        (AgentTaskAdmin, "delete_model", ("1",), "admin_legacy_task_write_disabled"),
        (PlatformAdmin, "delete_model", ("1",), "admin_platform_delete_disabled"),
    ],
)
async def test_direct_callers_of_write_paths_are_refused(view, method, args, detail):
    with pytest.raises(HTTPException) as caught:
        await getattr(view, method)(SimpleNamespace(), SimpleNamespace(), *args)
    assert (caught.value.status_code, caught.value.detail) == (403, detail)


def test_platform_and_source_cannot_be_deleted_through_the_console():
    assert PlatformAdmin.can_delete is False
    assert SourceAdmin.can_delete is False
