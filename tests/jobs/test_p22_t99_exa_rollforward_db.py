"""Canonical Exa and deployed discovery refusal on a private test socket."""

import json
import os
import socket
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.dispatcher import _execute_claimed
from app.models import Job, TenantUser
from app.models.managers.job_manager import JobManager
from app.models.planner import TaskRun
from app.services.ai import llm_client
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import task_run_service
from app.services.web_research import exa, fetcher, web_research_service
from app.services.web_research.yandex import YandexRunner, YandexSettings
from app.web.task_editor import web_plan
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

QUERY = "synthetic published evidence"
URL = "https://research.example/confirmed"
ROBOTS = "https://research.example/robots.txt"
SUMMARY = "Synthetic supported finding [1]."


@pytest.fixture(scope="session", autouse=True)
async def private_exa_regression_target():
    # A session-scoped prerequisite, before any function-scoped workspace seed.
    if os.getenv("P22_T99_EXA_REGRESSION") != "1" or require_isolated_schema() != "t99_effect_regression":
        pytest.skip("Requires an explicitly disposable T99 Exa regression database")
    async with async_session_maker() as session:
        assert await session.scalar(
            text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")
        )


async def _raw_plan(workspace, mode):
    plan, bindings = await web_plan(
        None,
        (workspace.tenants[0].id, workspace.user.id),
        {
            "web_mode": mode,
            "web_query": QUERY,
            "web_max_results": "1",
            "web_fetch_top_n": "1",
            "web_max_bytes": "250000",
            "web_timeout_seconds": "4.5",
            "schedule_type": "once",
        },
    )
    assert not bindings
    assert plan["steps"][0]["parameters"]["source"] == ("exa" if mode == "exa" else "global_web")
    assert plan["steps"][2]["parameters"]["method"] == "brief_v1"
    return json.dumps(plan)


async def _job_ids(tenant_id):
    async with async_session_maker() as session:
        return set(await session.scalars(select(Job.id).where(Job.tenant_id == tenant_id)))


async def test_ordinary_exa_canonical_run_and_deployed_policy_refusals(workspace, monkeypatch):
    assert not settings.NATIVE_EFFECT_REHEARSAL_ENABLED
    tenant_id = workspace.tenants[0].id
    monkeypatch.setattr(
        web_research_service,
        "deployment",
        YandexSettings(
            _env_file=None, enabled=False, tenant_id=0, daily_limit=0, folder_id="fixture", api_key="unused-fixture"
        ),
    )
    # Leave real deployment policy readers in place. An injected Yandex runner
    # object would instead send preferred_search through its nondeployment path.
    monkeypatch.setattr(web_research_service, "yandex_runner", None)
    paid = AsyncMock(side_effect=AssertionError("Yandex must not be invoked"))
    discovery = AsyncMock(return_value=[{"url": URL, "title": "Synthetic discovery result"}])
    model = AsyncMock(return_value={"content": SUMMARY})
    monkeypatch.setattr(YandexRunner, "__call__", paid)
    monkeypatch.setattr(exa, "search", discovery)
    monkeypatch.setattr(llm_client, "chat_with_fallback", model)

    def dns(host, port, *_args, **_kwargs):
        assert host == "research.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    async def http_fixture(url, timeout, max_bytes, **_kwargs):
        assert timeout <= 4.5 and max_bytes <= 250000
        if url == ROBOTS:
            return fetcher.RawHttpResponse(200, {"content-type": "text/plain"}, b"User-agent: *\nAllow: /\n")
        assert url == URL
        return fetcher.RawHttpResponse(
            200, {"content-type": "text/html"}, b"<title>Public fixture</title><body>Verified synthetic claim.</body>"
        )

    transport = AsyncMock(side_effect=http_fixture)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(fetcher, "_default_http_transport", transport)

    def no_transport():
        for boundary in (discovery, transport, model, paid):
            boundary.assert_not_called()

    jobs_before = await _job_ids(tenant_id)
    with workspace.scope():
        blocked = await task_service.create(CreateTask(title="Deployed global policy refuses this task"))
        global_plan = await _raw_plan(workspace, "global")
        preview = await execution_plan_service.preview(blocked.id, global_plan)
        assert not preview["runnable"] and preview["unavailable_reasons"] == ["provider_disabled"]
        with pytest.raises(ExecutionPlanError, match="^provider_disabled$"):
            await execution_plan_service.publish(blocked.id, blocked.version, global_plan, require_runnable=True)
        assert await execution_plan_service.get_reference(blocked.id) is None
    assert await _job_ids(tenant_id) == jobs_before
    no_transport()

    exa_plan = await _raw_plan(workspace, "exa")
    with workspace.scope():
        task = await task_service.create(CreateTask(title="Ordinary explicit Exa task"))
        preview = await execution_plan_service.preview(task.id, exa_plan)
        assert preview["runnable"] and preview["operations"] == ["web.search", "web.fetch", "web.analyze"]
        ref = await execution_plan_service.publish(task.id, task.version, exa_plan, require_runnable=True)
        admitted = await task_run_service.admit_manual(task.id, expected_revision=ref.revision, request_key="exa-done")
    no_transport()
    claimed = await JobManager.claim_job(admitted.job_id)
    assert claimed is not None and (await _execute_claimed(claimed))["status"] == "done"
    discovery.assert_awaited_once_with(QUERY, 1)
    assert [request.args[0] for request in transport.await_args_list] == [ROBOTS, URL]
    model.assert_awaited_once()
    paid.assert_not_called()
    async with async_session_maker() as session:
        run = await session.get(TaskRun, admitted.run_id)
        assert (run.status, run.task_id, run.revision, run.job_id) == ("done", task.id, ref.revision, admitted.job_id)
        assert run.result["coverage"] == "complete"
        assert {name: step["status"] for name, step in run.result["steps"].items()} == {
            "search": "done",
            "fetch": "done",
            "analyze": "done",
        }
        (brief,) = run.result["artifacts"]["analyze"]
        assert (brief["method"], brief["summary"]) == ("brief_v1", SUMMARY)
        assert [citation["url"] for citation in brief["citations"]] == [URL]

    for boundary in (discovery, transport, model, paid):
        boundary.reset_mock()
    with workspace.scope():
        revoked = await task_service.create(CreateTask(title="Exa membership revoked after admission"))
        ref = await execution_plan_service.publish(revoked.id, revoked.version, exa_plan, require_runnable=True)
        admitted = await task_run_service.admit_manual(
            revoked.id, expected_revision=ref.revision, request_key="revoked"
        )
    async with async_session_maker() as session, session.begin():
        member = (
            await session.scalars(
                select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
            )
        ).one()
        member.is_active = False

    claimed = await JobManager.claim_job(admitted.job_id)
    assert claimed is not None and (await _execute_claimed(claimed))["status"] == "failed"
    async with async_session_maker() as session:
        run = await session.get(TaskRun, admitted.run_id)
        assert run.status == "failed" and run.result["code"] == "task_authorization_lost"
        assert not run.result.get("steps") and run.checkpoint_encrypted is None
    no_transport()
