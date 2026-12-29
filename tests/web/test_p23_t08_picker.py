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
