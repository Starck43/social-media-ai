"""Completed tasks keep their limited deadline editor inside the task dialog."""

from datetime import date, datetime, timezone

import pytest
from bs4 import BeautifulSoup
from fastapi import Depends, FastAPI, Request
from fastapi.staticfiles import StaticFiles
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from app.admin.csrf import CSRFTokenManager
from app.core.database import async_session_maker
from app.models.planner import TaskRun
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.web.task_surface import router

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.fixture
async def client(workspace):
    async def web_context(request: Request):
        request.state.web_user = workspace.user
        request.state.tenant = workspace.tenants[0]

    server = FastAPI(dependencies=[Depends(web_context)])
    server.add_middleware(SessionMiddleware, secret_key="synthetic")
    server.mount("/static", StaticFiles(directory="app/static"), name="static")
    server.state.csrf_manager = CSRFTokenManager("synthetic")
    server.include_router(router, prefix="/web")
    async with AsyncClient(transport=ASGITransport(app=server), base_url="http://test") as browser:
        yield browser


def _deadline_form(response, path, *, editing):
    card = BeautifulSoup(response.text, "html.parser")
    assert card.select_one("[data-task-run-footer]")
    assert not card.select(".shell-sidebar, #navigation-drawer, #task-edit")
    assert card.select_one(f'form[action="{path}/reopen/preview?embedded=1"]')
    pane = card.select_one('[data-hub-tab-pane="edit"]')
    if editing:
        assert not pane.has_attr("hidden")
        assert card.select_one('[data-hub-tab-btn="edit"][aria-selected="true"]')
    (form,) = pane.select("form[data-limited-edit]")
    assert form["action"] == f"{path}/deadline?embedded=1"
    assert form.has_attr("data-retry-draft") == (response.status_code in {409, 422})
    return form["action"], {field["name"]: field["value"] for field in form.select("input[name]")}


@pytest.mark.parametrize("error", [409, 422])
async def test_completed_deadline_retry_stays_embedded(workspace, client, error):
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Completed task", due_date=date(2030, 1, 1)))
        done = (await task_service.complete(task.id, task.version)).task
        path = f"/web/tasks/{task.id}"
        card = await client.get(f"{path}?embedded=1&edit=1")
        assert card.status_code == 200
        action, fields = _deadline_form(card, path, editing=True)
        assert fields["expected_version"] == str(done.version)
        fields.update(due_date="2030-04-03", due_time="13:45")
        if error == 409:
            fields["expected_version"] = str(task.version)
        else:
            fields["due_date"] = ""

        rejected = await client.post(action, data=fields)
        assert rejected.status_code == error
        retry, draft = _deadline_form(rejected, path, editing=True)
        assert draft["expected_version"] == str(done.version)
        assert draft["due_date"] == fields["due_date"]
        assert draft["due_time"] == fields["due_time"]
        unchanged = await task_service.get(task.id)
        assert unchanged.version == done.version and unchanged.due_date == done.due_date

        draft["due_date"] = "2030-04-03"
        saved = await client.post(retry, data=draft)
        assert saved.status_code == 303
        assert saved.headers["location"] == f"{path}?embedded=1&saved=1"
        refreshed = await client.get(saved.headers["location"])
        assert refreshed.status_code == 200
        _, values = _deadline_form(refreshed, path, editing=False)
        assert values["due_date"] == draft["due_date"] and values["due_time"] == draft["due_time"]

        updated = await task_service.get(task.id)
        assert updated.status == "done" and updated.completed_at == done.completed_at
        assert updated.version == done.version + 1
        assert updated.due_at == datetime(2030, 4, 3, 13, 45, tzinfo=timezone.utc)
        async with async_session_maker() as db:
            assert await db.scalar(select(TaskRun.id).where(TaskRun.task_id == task.id)) is None
