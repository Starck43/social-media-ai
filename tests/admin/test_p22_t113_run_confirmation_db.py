"""Admin confirmations through the real planner and admission transaction, without workers."""

import json
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from sqlalchemy import select, update
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.admin.csrf import CSRFTokenManager, issue_token
from app.admin.work_task_ops import WorkTaskOpsAdmin
from app.core.database import async_session_maker
from app.models import ModelType, Permission, PlatformRole, TenantUser, User
from app.models.planner.task_run import TaskRun
from app.models.scheduling.job import Job
from app.services.task_execution_plans import execution_plan_service
from app.types import ActionType
from tests.jobs.test_p22_t04_run_admission_db import _publish

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _confirmation(workspace, task_id):
    # Supply the console identity normally loaded at login. Membership and task
    # authority are resolved independently against the synthetic workspace.
    resource = ModelType(resource_key="planner.task")
    permissions = [Permission(model_type=resource, action_type=a) for a in (ActionType.VIEW, ActionType.UPDATE)]
    role = PlatformRole(codename="operator", permissions=permissions)
    operator = User(id=workspace.user.id, is_active=True, role=role)
    app = SimpleNamespace(state=SimpleNamespace(csrf_manager=CSRFTokenManager("synthetic-console")))
    session = {"app_tenant_id": workspace.tenants[0].id}
    scope = {
        "type": "http",
        "path": "/admin/work-tasks/run",
        "app": app,
        "session": session,
        "state": {"admin_user": operator},
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
    }
    fields = {}

    async def capture(request, template, context):
        assert template == "sqladmin/action_confirm.html"
        fields.update({field["name"]: field["value"] for field in context["fields"]})
        fields.update(pks=context["pks"], csrf_token=issue_token(request))
        return Response()

    view = WorkTaskOpsAdmin()
    view._admin_ref = SimpleNamespace(base_url="/admin")
    view.templates = SimpleNamespace(TemplateResponse=capture)
    with workspace.scope():
        await view.run_confirm(Request(dict(scope, method="GET", query_string=urlencode({"pks": task_id}).encode())))
    body = urlencode(fields).encode()

    async def submit():
        async def receive():
            return {"type": "http.request", "body": body}

        request = Request(dict(scope, method="POST", query_string=b""), receive)
        with workspace.scope():
            response = await view.run_submit(request)
        assert response.status_code == 303
        return session.pop("admin_message")

    return submit


async def _republish(workspace, task_id):
    with workspace.scope():
        current = await execution_plan_service.get_reference(task_id)
        published = await execution_plan_service.load_for_admission(task_id, current.revision)
        plan = published.plan.model_dump(mode="json")
        plan["steps"][0]["max_items"] = 20
        updated = await execution_plan_service.publish(task_id, current.task_version, json.dumps(plan))
        assert updated.revision == current.revision + 1


async def _queue(workspace):
    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session:
        runs = await session.execute(
            select(TaskRun.id, TaskRun.task_id, TaskRun.revision, TaskRun.job_id, TaskRun.manual_actor_id).where(
                TaskRun.tenant_id == tenant_id
            )
        )
        jobs = await session.execute(select(Job.id, Job.task_run_id).where(Job.tenant_id == tenant_id))
        return runs.all(), jobs.all()


async def test_stale_first_submission_cannot_start_the_new_plan(workspace):
    task, _, _ = await _publish(workspace)
    submit = await _confirmation(workspace, task.id)
    await _republish(workspace, task.id)
    outcome = await submit()
    assert await _queue(workspace) == ([], [])
    assert outcome["type"] == "error" and "План изменился" in outcome["message"]


async def test_exact_retry_after_republish_keeps_the_original_run_and_job(workspace):
    task, reference, _ = await _publish(workspace)
    submit = await _confirmation(workspace, task.id)
    assert (await submit())["type"] == "success"
    runs, jobs = await _queue(workspace)
    (run,) = runs
    assert (run.task_id, run.revision, run.manual_actor_id) == (task.id, reference.revision, workspace.user.id)
    assert jobs == [(run.job_id, run.id)]

    await _republish(workspace, task.id)
    assert (await submit())["type"] == "success"
    assert await _queue(workspace) == (runs, jobs)


async def test_revoked_workspace_membership_blocks_confirmed_submission(workspace):
    task, _, _ = await _publish(workspace)
    submit = await _confirmation(workspace, task.id)
    async with async_session_maker() as session, session.begin():
        await session.execute(
            update(TenantUser)
            .where(TenantUser.tenant_id == workspace.tenants[0].id, TenantUser.user_id == workspace.user.id)
            .values(is_active=False)
        )
    with pytest.raises(HTTPException) as denied:
        await submit()
    assert denied.value.status_code == 404
    assert await _queue(workspace) == ([], [])
