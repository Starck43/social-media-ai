"""Task editor folder membership, separate from connection grants."""

import json

import pytest
from starlette.datastructures import FormData

from app.core.database import async_session_maker
from app.services.file_workspace.connections import create_mailru_connection, create_yandex_connection
from app.services.task_editor_drafts import clean_fields
from app.services.task_source_eligibility import eligible_sources
from app.types import ActionType
from app.web.task_editor import editor_plan, parse_execution_plan, task_service

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_lists(workspace):
    with workspace.scope():
        args = dict(tenant_id=workspace.tenants[0].id, actor_id=workspace.user.id)
        await create_yandex_connection(**args, label="First", root="/first", oauth_token="fake", folder_verified=True)
        await create_mailru_connection(**args, root="/second", secret='["user@mail.ru","fake"]')
        keys = [row["disk_key"] for row in (await eligible_sources("documents"))["sources"]]
        assert len(keys) == 2

        def form(items):
            return FormData([("task_type", "documents"), *(("disk_key", key) for key in items)])

        assert clean_fields(form(keys))["disk_key"] == keys
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.UPDATE)
            plan, _ = await editor_plan(session, identity, form(keys))
            assert [b.path for b in parse_execution_plan(json.dumps(plan)).bindings] == ["/first", "/second"]
            for bad in ([keys[0]] * 2, [keys[0], "invalid"], []):
                with pytest.raises(ValueError, match="disk_folder_required"):
                    await editor_plan(session, identity, form(bad))
            plan, _ = await editor_plan(session, identity, form(keys[1:]))
            assert len(plan["bindings"]) == 1
        assert len((await eligible_sources("documents"))["sources"]) == 2


async def test_draft_without_folder_has_remedy_and_no_run(workspace):
    from urllib.parse import urlsplit

    from bs4 import BeautifulSoup
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import select

    from app.main import create_application
    from app.models.planner.task_run import TaskRun
    from app.services.task_editor_drafts import read_draft
    from tests.shared.web_session import session_cookie

    async with AsyncClient(transport=ASGITransport(app=create_application()), base_url="http://testserver") as client:
        client.cookies.set(
            "session", session_cookie(workspace.user, workspace.tenants[0].id), domain="testserver.local"
        )
        page = BeautifulSoup((await client.get("/web/tasks/new")).text, "html.parser")
        csrf = page.select_one("[data-task-editor] input[name=_csrf]")["value"]
        for fields, status in [
            ({"_csrf": "bad"}, 403),
            ({"access": "read"}, 400),
            ({"scope": "invalid", "action": "return"}, 403),
            ({}, 403),
        ]:
            response = await client.post(
                "/web/tasks/folders/1/select",
                data={"_csrf": csrf, "key": "0" * 64, "action": "open", "task_id": "0", "access": "list", **fields},
            )
            assert response.status_code == status
        response = await client.post(
            "/web/tasks/new",
            data={"_csrf": csrf, "intent": "save", "task_type": "documents", "title": "Draft", "disk_limit": "11"},
        )
        assert response.status_code == 303
        task_id = int(urlsplit(response.headers["location"]).path.split("/")[-1])
        page = await client.get(f"/web/tasks/{task_id}?edit=1")
        assert "Для запуска выберите папку" in page.text
        with workspace.scope():
            assert (await read_draft(task_id))["disk_limit"] == "11"
            async with async_session_maker() as session:
                assert not await session.scalar(select(TaskRun.id).where(TaskRun.task_id == task_id))
