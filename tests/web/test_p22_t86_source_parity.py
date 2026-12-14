"""Source discovery is never an authorization token (isolated PostgreSQL only)."""

import asyncio
import json

import pytest
import typer
from httpx import ASGITransport, AsyncClient

from app.agent.toolset import work_tasks as tool
from app.core.database import async_session_maker
from app.main import create_application
from app.models.integrations.connection import WorkspaceConnection
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from cli.commands import work_tasks as cli
from tests.jobs.test_p22_t03_execution_plan_db import _connection
from tests.shared.execution_plan_payloads import mail_plan
from tests.shared.web_session import access_token, session_cookie
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def test_selected_binding_is_rechecked_after_publication(workspace):
    require_isolated_schema()
    connection_id, pin = await _connection(workspace)
    with workspace.scope():
        note = await task_service.create(CreateTask(title="Manual, no account"))
        assert await execution_plan_service.get_reference(note.id) is None
        assert (await tool.work_task_sources("manual"))["sources"] == []
        (choice,) = (await tool.work_task_sources("mail"))["sources"]
        assert choice["binding"]["credential_pin"]["digest"] == pin
        plan = mail_plan(connection_id, pin)
        plan["bindings"] = [{"name": "inbox", **choice["binding"]}]
        raw = json.dumps(plan)
        await execution_plan_service.preview(note.id, raw)
        wrong = plan | {"bindings": [plan["bindings"][0] | {"capability": "yandex_disk.folders.list"}]}
        with pytest.raises(ExecutionPlanError):
            await execution_plan_service.publish(note.id, note.version, json.dumps(wrong))
        assert await execution_plan_service.get_reference(note.id) is None
        published = await execution_plan_service.publish(note.id, note.version, raw)
        admitted = await execution_plan_service.load_for_admission(note.id, published.revision)
        assert admitted.resources[0].selection.path == "INBOX"
    with workspace.scope(1):
        assert (await tool.work_task_sources("mail"))["sources"] == []
        foreign = await task_service.create(CreateTask(title="Different workspace"))
        with pytest.raises(ExecutionPlanError):
            await execution_plan_service.preview(foreign.id, raw)
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            row = await session.get(WorkspaceConnection, connection_id)
            row.state = "reauth"
        assert (await tool.work_task_sources("mail"))["sources"] == []
        with pytest.raises(ExecutionPlanError, match="reauth_required"):
            await execution_plan_service.load_for_admission(note.id, published.revision)
        with pytest.raises(ExecutionPlanError):
            await execution_plan_service.preview(note.id, raw)


async def test_discovery_parity_and_denial(workspace, monkeypatch, capsys):
    require_isolated_schema()
    await _connection(workspace)
    tenant = workspace.tenants[0].id
    with workspace.scope():
        expected = await tool.work_task_sources("mail")
        assert len(expected["sources"]) == 1
        assert "synthetic@example.invalid" not in repr(expected)
        assert "synthetic-fixture" not in repr(expected)
        assert "error" in await tool.work_task_sources("unknown")
    app = create_application()
    for user in (workspace.user, workspace.other_user):
        headers = {"Authorization": "Bearer " + access_token(user), "X-Tenant-Id": str(tenant)}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            api = await client.get("/api/v2/tasks/eligible-sources?task_kind=mail", headers=headers)
            client.cookies.set("session", session_cookie(user, tenant), domain="testserver.local")
            web = await client.get("/web/tasks/eligible-sources?task_kind=mail")
            if user.id == workspace.user.id:
                assert web.status_code == api.status_code == 200
                assert web.json() == api.json() == expected
                assert (await client.get("/web/tasks/eligible-sources?task_kind=unknown")).status_code == 422
                assert (
                    await client.get("/api/v2/tasks/eligible-sources?task_kind=unknown", headers=headers)
                ).status_code == 422
            else:
                assert web.status_code == api.status_code == 403
                assert "Synthetic inbox" not in web.text + api.text
    # Exercise the actual CLI membership resolver outside all ambient grants.
    monkeypatch.setitem(cli._SCOPE, "tenant", str(tenant))
    monkeypatch.setitem(cli._SCOPE, "user", str(workspace.user.id))
    capsys.readouterr()
    await asyncio.to_thread(cli.sources_cmd, "mail")
    assert json.loads(capsys.readouterr().out) == expected
    monkeypatch.setitem(cli._SCOPE, "user", str(workspace.other_user.id))
    with pytest.raises((typer.Exit, PermissionError)):
        await asyncio.to_thread(cli.sources_cmd, "mail")
    assert "Synthetic inbox" not in capsys.readouterr().out


async def test_social_picker_pin_previews_a_selected_source_and_rechecks_lost_access(workspace, vk_sources):
    from app.models import Source

    require_isolated_schema()
    own, foreign = vk_sources
    with workspace.scope():
        sources = (await tool.work_task_sources("social"))["sources"]
        assert [row["binding"]["resource_id"] for row in sources] == [own]
        binding = sources[0]["binding"]
        assert own != foreign and binding["capability"] == "vk.posts.read"
        card = await task_service.create(CreateTask(title="Synthetic catalog to preview"))
        draft = {
            "social_plan": {
                "platforms": ["vk"],
                "source_scope": "selected",
                "source_ids": [binding["resource_id"]],
                "vk_access": binding["credential_pin"]["selection"],
                "window": {"type": "rolling", "days": 7},
                "trigger": {"type": "once"},
            }
        }
        preview = await tool.work_task_preview(card.id, draft)
        assert preview["runnable"] and preview["operations"] == ["social.collect"]
        assert "error" in await tool.work_task_publish(card.id, card.version, draft)
        saved = await tool.work_task_publish(card.id, preview["task_version"], preview["execution_plan"])
        assert saved["revision"] == 1
        async with async_session_maker() as db, db.begin():
            (await db.get(Source, own)).is_active = False
        assert (await tool.work_task_sources("social"))["sources"] == []
        assert "error" in await tool.work_task_preview(card.id, draft)
        with pytest.raises(ExecutionPlanError, match="resource_unavailable"):
            await execution_plan_service.load_for_admission(card.id, saved["revision"])
