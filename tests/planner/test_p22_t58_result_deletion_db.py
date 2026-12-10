"""Real PostgreSQL: task deletion isolation and independent workspace retention."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentScenario, AIAnalytics, CollectedItem, Job, Tenant
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.result_retention import prune_result_overrides, retention_days
from app.services.task_run_worker import project_job_status
from app.services.workspace.task_result_deletion import delete_task_results
from app.services.workspace.task_results_view import task_results_payload

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _task(workspace, source_id, *, analysis=False):
    plan = {
        "version": 1,
        "dry_run": True,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk"],
                "window": {"type": "rolling", "days": 7},
            }
        ],
    }
    if analysis:
        async with async_session_maker() as session, session.begin():
            scenario = AgentScenario(
                tenant_id=workspace.tenants[0].id, name="Retention scenario", base_prompt="Analyze"
            )
            session.add(scenario)
            await session.flush()
            scenario_id = scenario.id
        plan["steps"].append(
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": scenario_id,
            }
        )
    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="Result deletion"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
    return task.id


async def _run(workspace, task_id, source_id, result_id, *, kind="collected"):
    with workspace.scope():
        run = await api.run_task(task_id, f"delete-{task_id}")
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, run.job_id, with_for_update=True)
        job.status = "done"
        await project_job_status(session, workspace.tenants[0].id, run.run_id, run.job_id, "done")
        row = await session.get(TaskRun, run.run_id)
        row.result = {
            "artifacts": {"step": [{"kind": kind, "id": result_id, "source_ids": [source_id]}]},
            "steps": {"collect": {"count": 1}},
        }
    return run.run_id


async def _raw(tenant_id, source_id, suffix="one", **kwargs):
    async with async_session_maker() as session, session.begin():
        row = CollectedItem(
            tenant_id=tenant_id,
            source_id=source_id,
            platform="vk",
            external_id=suffix,
            content_hash=suffix,
            text="Stored publication",
            **kwargs,
        )
        session.add(row)
        await session.flush()
        return row.id


async def test_collect_delete_removes_content_but_preserves_history_and_other_tenant(
    workspace, vk_sources, monkeypatch
):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, foreign_source = vk_sources
    own_id = await _raw(workspace.tenants[0].id, source_id)
    foreign_id = await _raw(workspace.tenants[1].id, foreign_source)
    task_id = await _task(workspace, source_id)
    run_id = await _run(workspace, task_id, source_id, own_id)
    with workspace.scope():
        assert (await task_results_payload(task_id))["collected_items"]
        counts = await delete_task_results(task_id, "collected")
        assert counts == {"removed": 1, "deleted": 1, "retained_shared": 0}
        assert not (await task_results_payload(task_id))["collected_items"]
        assert (await delete_task_results(task_id, "collected"))["removed"] == 0
    async with async_session_maker() as session:
        assert await session.get(CollectedItem, own_id) is None
        assert await session.get(CollectedItem, foreign_id) is not None
        assert (await session.get(TaskRun, run_id)).result["steps"] == {"collect": {"count": 1}}


async def test_shared_results_removed_only_from_selected_task(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    raw_id = await _raw(workspace.tenants[0].id, source_id)
    first = await _task(workspace, source_id)
    second = await _task(workspace, source_id)
    await _run(workspace, first, source_id, raw_id)
    await _run(workspace, second, source_id, raw_id)
    with workspace.scope():
        assert (await delete_task_results(first, "collected"))["retained_shared"] == 1
        assert not (await task_results_payload(first))["collected_items"]
        assert (await task_results_payload(second))["collected_items"]


async def test_analysis_deletion_preserves_raw_and_refuses_raw_action(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    raw_id = await _raw(workspace.tenants[0].id, source_id)
    async with async_session_maker() as session, session.begin():
        row = AIAnalytics(
            tenant_id=workspace.tenants[0].id,
            source_id=source_id,
            analysis_fingerprint="deletion",
            summary_data={"analysis_summary": "Conclusion"},
        )
        session.add(row)
        await session.flush()
        result_id = row.id
    task_id = await _task(workspace, source_id, analysis=True)
    await _run(workspace, task_id, source_id, result_id, kind="analysis")
    with workspace.scope():
        with pytest.raises(ValueError, match="collection_only_required"):
            await delete_task_results(task_id, "collected")
        assert (await delete_task_results(task_id, "analysis"))["deleted"] == 1
    async with async_session_maker() as session:
        assert await session.get(AIAnalytics, result_id) is None
        assert await session.get(CollectedItem, raw_id) is not None


async def test_delete_requires_actor_permissions_and_terminal_runs(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    task_id = await _task(workspace, source_id)
    with workspace.scope(grants=frozenset()):
        with pytest.raises(PermissionError):
            await delete_task_results(task_id, "collected")
    with workspace.scope():
        await api.run_task(task_id, "unfinished")
        with pytest.raises(ValueError, match="task_has_unfinished_runs"):
            await delete_task_results(task_id, "collected")


async def test_independent_retention_windows_and_default_no_activation(workspace, vk_sources):
    source_id, foreign_source = vk_sources
    now = datetime.now(timezone.utc)
    own_id = await _raw(workspace.tenants[0].id, source_id, created_at=now - timedelta(days=10))
    foreign_id = await _raw(workspace.tenants[1].id, foreign_source, created_at=now - timedelta(days=100))
    async with async_session_maker() as session, session.begin():
        tenant = await session.get(Tenant, workspace.tenants[0].id)
        tenant.raw_retention_days = 7
        tenant.analysis_retention_days = 30
        recent = AIAnalytics(
            tenant_id=tenant.id,
            source_id=source_id,
            analysis_fingerprint="retention-recent",
            summary_data={},
            updated_at=now - timedelta(days=10),
        )
        old = AIAnalytics(
            tenant_id=tenant.id,
            source_id=source_id,
            analysis_fingerprint="retention-old",
            summary_data={},
            updated_at=now - timedelta(days=31),
        )
        session.add_all([recent, old])
        await session.flush()
        recent_id, old_id = recent.id, old.id
    with workspace.scope(1):
        assert await prune_result_overrides(tenant_id=workspace.tenants[1].id, now=now) == {
            "analytics_deleted": 0,
            "raw_deleted": 0,
        }
    with workspace.scope():
        assert await prune_result_overrides(tenant_id=workspace.tenants[0].id, now=now) == {
            "analytics_deleted": 1,
            "raw_deleted": 1,
        }
    async with async_session_maker() as session:
        assert await session.get(CollectedItem, own_id) is None
        assert await session.get(CollectedItem, foreign_id) is not None
        assert await session.get(AIAnalytics, old_id) is None
        assert await session.get(AIAnalytics, recent_id) is not None


async def test_retention_validation():
    assert retention_days("") is None
    assert retention_days(" 30 ") == 30
    for value in ("0", "-1", "3651", "1.5", "1e2", "abc", "١"):
        with pytest.raises(ValueError):
            retention_days(value)


async def test_settings_persist_windows_and_reject_csrf_and_nonmanager(workspace):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from starlette.requests import Request

    from app.admin.csrf import CSRFTokenManager
    from app.core.access_catalog import workspace_grants
    from app.models import TenantUser
    from app.web.perms import WebPerms
    from app.web.settings import retention_update

    tenant_id = workspace.tenants[0].id
    async with async_session_maker() as session:
        membership = await session.scalar(
            select(TenantUser).where(TenantUser.tenant_id == tenant_id, TenantUser.user_id == workspace.user.id)
        )
    csrf = CSRFTokenManager("synthetic-csrf-secret")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/web/settings/retention",
            "headers": [],
            "session": {},
            "app": SimpleNamespace(state=SimpleNamespace(csrf_manager=csrf)),
        }
    )
    request.state.tenant_id = tenant_id
    request.state.web_user = workspace.user
    request.state.web_perms = WebPerms(workspace.user, [membership], tenant_id, workspace_grants("owner"))
    with workspace.scope():
        with pytest.raises(HTTPException) as error:
            await retention_update(request, analysis_days="45", raw_days="60", token="invalid", tenant_id=None)
        assert error.value.status_code == 403
        response = await retention_update(
            request, analysis_days="45", raw_days="60", token=csrf.generate_token(), tenant_id=None
        )
        assert response.status_code == 303
        async with async_session_maker() as session:
            saved = await session.get(Tenant, tenant_id)
            assert (saved.analysis_retention_days, saved.raw_retention_days) == (45, 60)
        response = await retention_update(
            request, analysis_days="0", raw_days="7", token=csrf.generate_token(), tenant_id=None
        )
        async with async_session_maker() as session:
            saved = await session.get(Tenant, tenant_id)
            assert (saved.analysis_retention_days, saved.raw_retention_days) == (45, 60)
        request.state.web_perms = WebPerms(workspace.user, [], tenant_id, frozenset())
        response = await retention_update(
            request, analysis_days="1", raw_days="1", token=csrf.generate_token(), tenant_id=None
        )
        assert response.status_code == 302
        async with async_session_maker() as session:
            saved = await session.get(Tenant, tenant_id)
            assert (saved.analysis_retention_days, saved.raw_retention_days) == (45, 60)


async def test_retention_requires_scope(workspace):
    from app.core.tenant_context import TenantContextError

    with pytest.raises(TenantContextError):
        await prune_result_overrides()
    with workspace.scope():
        with pytest.raises(TenantContextError):
            await prune_result_overrides(tenant_id=workspace.tenants[1].id)


async def test_delete_route_requires_csrf_confirmation_and_refreshes_results(workspace, vk_sources, monkeypatch):
    from types import SimpleNamespace
    from urllib.parse import urlencode

    from fastapi import HTTPException
    from starlette.requests import Request

    from app.admin.csrf import CSRFTokenManager
    from app.web.task_surface import task_results_delete

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    raw_id = await _raw(workspace.tenants[0].id, source_id)
    task_id = await _task(workspace, source_id)
    await _run(workspace, task_id, source_id, raw_id)
    csrf = CSRFTokenManager("synthetic-csrf-secret")

    def request_form(**data):
        async def receive():
            return {"type": "http.request", "body": urlencode(data).encode(), "more_body": False}

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/web/tasks/{task_id}/results/delete",
                "headers": [(b"content-type", b"application/x-www-form-urlencoded"), (b"accept", b"application/json")],
                "app": SimpleNamespace(state=SimpleNamespace(csrf_manager=csrf)),
            },
            receive,
        )

    with workspace.scope():
        for data, status in [
            ({"_csrf": "invalid", "kind": "collected", "confirm": "yes"}, 403),
            ({"_csrf": csrf.generate_token(), "kind": "collected"}, 400),
        ]:
            with pytest.raises(HTTPException) as error:
                await task_results_delete(request_form(**data), task_id)
            assert error.value.status_code == status
            assert (await task_results_payload(task_id))["collected_items"]
        response = await task_results_delete(
            request_form(_csrf=csrf.generate_token(), kind="collected", confirm="yes"), task_id
        )
        assert response.status_code == 200
        assert not (await task_results_payload(task_id))["collected_items"]
