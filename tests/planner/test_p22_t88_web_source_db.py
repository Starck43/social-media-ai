"""One authorized web task across UI, agent, CLI and API. Socket-only isolated PostgreSQL."""

import asyncio
import json
import socket
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from bs4 import BeautifulSoup
from docx import Document
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.agent.toolset import work_tasks as tool
from app.core.database import async_session_maker
from app.core.pii import decrypt_pii
from app.jobs.dispatcher import _execute_claimed
from app.main import create_application
from app.models import WorkspaceRole
from app.models.managers.job_manager import JobManager
from app.models.managers.tenant_manager import TenantUserManager
from app.models.planner import TaskRun
from app.services.ai import llm_client
from app.services.web_research import ProviderCapabilityConfig, fetcher, web_research_service
from cli.commands import work_tasks as cli
from tests.planner import test_p22_t71_web_editor_db as t71
from tests.shared.web_session import access_token, session_cookie
from tests.support.schema_guard import require_isolated_schema

web_editor_client = t71.web_editor_client
web_scenario = t71.web_scenario
pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


@pytest.mark.parametrize("custom", [False, True])
async def test_public_research_same_run_and_scoped_evidence(
    workspace, web_editor_client, web_scenario, monkeypatch, capsys, tmp_path, custom
):
    require_isolated_schema()
    tenant = workspace.tenants[0].id
    original = socket.getaddrinfo
    urls = ["https://research.example/" + name for name in ("used", "unused", "login")]

    def dns(host, port, *args, **kwargs):
        if host == "research.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original(host, port, *args, **kwargs)

    async def transport(url, timeout, max_bytes, **kwargs):
        assert timeout <= 4.5 and max_bytes <= 250000
        if url.endswith("/robots.txt"):
            return fetcher.RawHttpResponse(200, {"content-type": "text/plain"}, b"User-agent: *\nAllow: /\n")
        assert url in urls
        body = b"<title>Public</title><body>Verified public claim.</body>"
        if url == urls[2]:
            body = b"<title>Login</title><body>Sign in to continue<input type='password'></body>"
        return fetcher.RawHttpResponse(200, {"content-type": "text/html"}, b"<html>" + body + b"</html>")

    runner = AsyncMock(return_value=[{"url": url, "title": "Discovery hit"} for url in urls])
    model = AsyncMock(return_value={"content": "Supported answer [1]."})
    monkeypatch.setattr(
        web_research_service,
        "capability_config",
        ProviderCapabilityConfig(yandex_api_key="fixture", yandex_folder_id="fixture", yandex_live_enabled=True),
    )
    monkeypatch.setattr(web_research_service, "yandex_runner", runner)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(fetcher, "_default_http_transport", transport)
    monkeypatch.setattr(llm_client, "chat_with_fallback", model)
    with workspace.scope():
        form = {
            **t71._form(web_scenario if custom else "", "global"),
            "web_urls": "",
            "web_save_evidence": "",
            "title": "Public research",
            "visibility": "workspace",
            "schedule_type": "once",
            "_csrf": "synthetic-token",
            "intent": "publish",
        }
        saved = await web_editor_client.post("/web/tasks/new", data=form)
        assert saved.status_code == 303, saved.text
        href = saved.headers["location"].split("?", 1)[0]
        task_id = int(href.rsplit("/", 1)[1])
        reopened = await web_editor_client.get(f"{href}/automation")
        assert reopened.status_code == 200 and 'name="web_mode" value="global"' in reopened.text
        assert "Яндекс" in reopened.text and 'value="public evidence"' in reopened.text
        selected = await tool.work_task_sources("web")
        assert not selected["sources"] and selected["public_search"]["available"]
        stored = await tool.work_task_plan_get(task_id)
        plan = stored["plan"]
        assert not plan["bindings"] and plan["steps"][0]["parameters"]["source"] == "global_web"
        assert (await tool.work_task_preview(task_id, plan))["runnable"]
    app = create_application()
    headers = {"Authorization": "Bearer " + access_token(workspace.user), "X-Tenant-Id": str(tenant)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.get("/api/v2/tasks/eligible-sources?task_kind=web", headers=headers)).json() == selected
        preview = await client.post(f"/api/v2/tasks/{task_id}/plan/preview", headers=headers, json={"plan": plan})
        assert preview.status_code == 200 and preview.json()["runnable"], preview.text
    monkeypatch.setitem(cli._SCOPE, "tenant", str(tenant))
    monkeypatch.setitem(cli._SCOPE, "user", str(workspace.user.id))
    draft = tmp_path / "web.json"
    draft.write_text(json.dumps(plan))
    capsys.readouterr()
    await asyncio.to_thread(cli.preview_cmd, task_id, str(draft))
    assert json.loads(capsys.readouterr().out)["runnable"]
    runner.assert_not_awaited()
    model.assert_not_awaited()
    with workspace.scope():
        receipt = await tool.work_task_run(task_id, "t88-web", stored["revision"])
    job = await JobManager.claim_job(receipt["job_id"])
    assert job is not None
    outcome = await _execute_claimed(job)
    assert outcome["status"] == "done", outcome
    runner.assert_awaited_once_with("public evidence", 4)
    model.assert_awaited_once()
    run_id = receipt["run_id"]
    async with async_session_maker() as session:
        run = await session.get(TaskRun, run_id)
        snapshot = json.loads(decrypt_pii(run.admitted_inputs_encrypted))
        assert run.result["coverage"] == "partial"
        assert snapshot["plan"]["steps"] == plan["steps"]
        assert snapshot["plan"]["steps"][1]["parameters"]["max_bytes"] == 250000
        if custom:
            assert str(web_scenario) in snapshot["methodology"]["scenarios"]
        else:
            assert snapshot["plan"]["steps"][2]["parameters"]["method"] == "brief_v1"
    with workspace.scope():
        expected = await tool.work_task_read_results(task_id, run_id)
        (brief,) = expected["web_research"]
        assert brief["run_id"] == run_id and brief["summary"] == "Supported answer [1]."
        assert [x["url"] for x in brief["citations"]] == urls[:1]
        assert [x["url"] for x in brief["uncited"]] == urls[1:2]
        assert brief["refusals"][0]["url"] == urls[2]
        assert "Verified public claim" not in repr(expected)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get(f"/api/v2/tasks/{task_id}/results?run_id={run_id}", headers=headers)
        assert response.status_code == 200 and response.json()["web_research"] == [brief], response.text
        client.cookies.set("session", session_cookie(workspace.user, tenant), domain="testserver.local")
        html = await client.get(f"/web/tasks/{task_id}/results?partial=1")
        assert html.status_code == 200 and brief["summary"] in html.text
        assert f'href="{urls[0]}"' in html.text and f'href="{urls[1]}"' not in html.text
    capsys.readouterr()
    await asyncio.to_thread(cli.task_results_cmd, task_id, run_id, 20, True)
    assert json.loads(capsys.readouterr().out)["web_research"] == [brief]
    with workspace.scope(1):
        refused = await tool.work_task_read_results(task_id, run_id)
        assert "error" in refused and brief["summary"] not in repr(refused)

    if not custom:
        await _assert_export_follows_membership(app, workspace, task_id, run_id, brief, urls[0])


async def _assert_export_follows_membership(app, workspace, task_id, run_id, brief, source_url):
    tenant_id = workspace.tenants[0].id
    route = f"/web/tasks/{task_id}/results?partial=1"
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as member:
        member.cookies.set("session", session_cookie(workspace.other_user, tenant_id), domain="testserver.local")
        # The task subpage requires scheduling.task.view; the viewer preset lacks it.
        viewer = await member.get(route)
        assert viewer.status_code == 403
        assert brief["summary"] not in viewer.text

        manager = TenantUserManager()
        members = await manager.web_memberships(workspace.other_user.id)
        binding = next(m for m in members if m.tenant_id == tenant_id)
        async with async_session_maker() as session:
            manager_role_id = await session.scalar(select(WorkspaceRole.id).where(WorkspaceRole.codename == "manager"))
        assert manager_role_id is not None
        # The ordinary owner action selects the smallest existing role with
        # scheduling.task.view, source view and analysis result view.
        with workspace.scope():
            assert await manager.change_member_role(
                tenant_id=tenant_id, membership_id=binding.id, role_id=manager_role_id
            )
        page = await member.get(route)
        assert page.status_code == 200, page.text
        link = BeautifulSoup(page.text, "html.parser").select_one('a[download][href$="/docx"]')
        assert link is not None
        href = link["href"]
        assert href.startswith(f"/web/tasks/{task_id}/results/export/web/{run_id}/{run_id}/")
        downloaded = await member.get(href)
        assert downloaded.status_code == 200
        assert downloaded.headers["cache-control"] == "private, no-store"
        assert downloaded.headers["content-disposition"].endswith(f'-{run_id}-{run_id}.docx"')
        text = "\n".join(p.text for p in Document(BytesIO(downloaded.content)).paragraphs)
        assert brief["summary"] in text and source_url in text

        with workspace.scope():
            assert await manager.disable_web_member(tenant_id=tenant_id, membership_id=binding.id)
        assert not any(m.tenant_id == tenant_id for m in await manager.web_memberships(workspace.other_user.id))

        # Same existing browser session and exact saved download link, now without workspace membership.
        refused = await member.get(href, follow_redirects=False)
        assert refused.status_code == 302 and refused.headers["location"] == "/invite"
        assert "content-disposition" not in refused.headers
        assert brief["summary"] not in refused.text and source_url not in refused.text

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as owner:
        owner.cookies.set("session", session_cookie(workspace.user, tenant_id), domain="testserver.local")
        control = await owner.get(href)
        assert control.status_code == 200
        assert brief["summary"] in "\n".join(p.text for p in Document(BytesIO(control.content)).paragraphs)
