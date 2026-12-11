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


async def _run(workspace, task_id, source_id, result_id, *, kind="collected", admitted=None):
    with workspace.scope():
        run = admitted or await api.run_task(task_id, f"delete-{task_id}")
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
    foreign_id = await _raw(workspace.tenants[1].id, foreign_source)
    task_id = await _task(workspace, source_id)
    with workspace.scope():
        admitted = await api.run_task(task_id, "owned-collection")
    own_id = await _raw(workspace.tenants[0].id, source_id, run_id=admitted.job_id)
    run_id = await _run(workspace, task_id, source_id, own_id, admitted=admitted)
    with workspace.scope():
        assert (await task_results_payload(task_id))["collected_items"]
        counts = await delete_task_results(task_id, "collected")
        assert counts == {"removed": 1, "deleted": 1, "retained_shared": 0}
        assert not (await task_results_payload(task_id))["collected_items"]
        assert (await delete_task_results(task_id, "collected"))["removed"] == 0
    async with async_session_maker() as session:
        tombstone = await session.get(CollectedItem, own_id)
        assert tombstone is not None and tombstone.text is None and tombstone.content_hash == "one"
        assert tombstone.selection_status == "deleted"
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
    task_id = await _task(workspace, source_id, analysis=True)
    with workspace.scope():
        admitted = await api.run_task(task_id, "owned-analysis")
        from app.models import Source
        from app.services.ai.analyzer import AIAnalyzer

        source = await Source.objects.get(id=source_id)
        row = await AIAnalyzer()._save_analysis(
            analysis_results={"text_analysis": {"parsed": {"is_meaningful": True, "analysis_summary": "Conclusion"}}},
            unified_summary={"analysis_summary": "Conclusion"},
            source=source,
            content_stats={},
            platform_name="vk",
            analysis_fingerprint="deletion",
            producer_job_id=admitted.job_id,
        )
        assert row is not None
        assert row.producer_job_id == admitted.job_id
        result_id = row.id
    await _run(workspace, task_id, source_id, result_id, kind="analysis", admitted=admitted)
    with workspace.scope():
        with pytest.raises(ValueError, match="collection_only_required"):
            await delete_task_results(task_id, "collected")
        assert (await delete_task_results(task_id, "analysis"))["deleted"] == 1
    async with async_session_maker() as session:
        assert await session.get(AIAnalytics, result_id) is None
        assert await session.get(CollectedItem, raw_id) is not None


async def test_delete_all_removes_scenario_results_and_related_raw(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    task_id = await _task(workspace, source_id, analysis=True)
    with workspace.scope():
        admitted = await api.run_task(task_id, "owned-analysis-all")
        raw_id = await _raw(workspace.tenants[0].id, source_id, run_id=admitted.job_id)
        from app.models import Source
        from app.services.ai.analyzer import AIAnalyzer

        source = await Source.objects.get(id=source_id)
        row = await AIAnalyzer()._save_analysis(
            analysis_results={"text_analysis": {"parsed": {"is_meaningful": True, "analysis_summary": "Conclusion"}}},
            unified_summary={"analysis_summary": "Conclusion"},
            source=source,
            content_stats={},
            platform_name="vk",
            analysis_fingerprint="deletion-all",
            producer_job_id=admitted.job_id,
        )
        assert row is not None
        result_id = row.id
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, admitted.job_id, with_for_update=True)
        job.status = "done"
        await project_job_status(session, workspace.tenants[0].id, admitted.run_id, admitted.job_id, "done")
        run_row = await session.get(TaskRun, admitted.run_id)
        run_row.result = {
            "artifacts": {
                "step": [
                    {"kind": "collected", "id": raw_id, "source_ids": [source_id]},
                    {"kind": "analysis", "id": result_id, "source_ids": [source_id]},
                ]
            },
            "steps": {"collect": {"count": 1}},
        }
    with workspace.scope():
        counts = await delete_task_results(task_id, "all")
        assert counts == {"removed": 2, "deleted": 2, "retained_shared": 0}
        payload = await task_results_payload(task_id)
        assert not payload["conclusions"] and not payload["collected_items"]
    async with async_session_maker() as session:
        assert await session.get(AIAnalytics, result_id) is None
        tombstone = await session.get(CollectedItem, raw_id)
        assert tombstone is not None and tombstone.text is None and tombstone.selection_status == "deleted"
        assert tombstone.content_hash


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


@pytest.mark.parametrize("kind", ["collected", "analysis"])
async def test_unattributed_source_content_is_detached_not_reclaimed(workspace, vk_sources, monkeypatch, kind):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    if kind == "collected":
        result_id = await _raw(workspace.tenants[0].id, source_id)
        model = CollectedItem
    else:
        model = AIAnalytics
        with workspace.scope():
            row = await AIAnalytics.objects.create(
                source_id=source_id, summary_data={}, analysis_fingerprint="historical"
            )
            assert row.producer_job_id is None
            result_id = row.id
    task_id = await _task(workspace, source_id, analysis=kind == "analysis")
    await _run(workspace, task_id, source_id, result_id, kind=kind)
    with workspace.scope():
        assert await delete_task_results(task_id, kind) == {"removed": 1, "deleted": 0, "retained_shared": 1}
        view = await task_results_payload(task_id)
        assert not view["collected_items" if kind == "collected" else "conclusions"]
    async with async_session_maker() as session:
        assert await session.get(model, result_id) is not None


async def test_analysis_provenance_never_claims_reused_or_shared_rows(workspace, vk_sources):
    source_id, _ = vk_sources
    with workspace.scope():
        original = await AIAnalytics.objects.create(source_id=source_id, summary_data={}, _producer_job_id=10101)
        assert original.producer_job_id == 10101
        same = await AIAnalytics.objects.update_by_id(original.id, summary_data={"same": True}, _producer_job_id=10101)
        assert same.producer_job_id == 10101
        shared = await AIAnalytics.objects.update_by_id(
            original.id, summary_data={"other": True}, _producer_job_id=20202
        )
        assert shared.producer_job_id is None
        reused = await AIAnalytics.objects.update_by_id(original.id, summary_data={}, _producer_job_id=10101)
        assert reused.producer_job_id is None
        with pytest.raises(ValueError, match="server-managed"):
            await AIAnalytics.objects.update_by_id(original.id, producer_job_id=10101)


async def test_compacted_other_task_reference_cannot_make_source_content_exclusive(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    first = await _task(workspace, source_id)
    with workspace.scope():
        admitted = await api.run_task(first, "source-owner")
    raw_id = await _raw(workspace.tenants[0].id, source_id, run_id=admitted.job_id)
    await _run(workspace, first, source_id, raw_id, admitted=admitted)
    other = await _task(workspace, source_id)
    other_run = await _run(workspace, other, source_id, raw_id)
    async with async_session_maker() as session, session.begin():
        compacted = await session.get(TaskRun, other_run)
        compacted.result = {"history_expired": True}
        compacted.admitted_inputs_encrypted = ""
    with workspace.scope():
        result = await delete_task_results(first, "collected")
        assert result == {"removed": 1, "deleted": 0, "retained_shared": 1}
    async with async_session_maker() as session:
        assert await session.get(CollectedItem, raw_id) is not None


async def test_collection_fallback_without_collect_only_plan_hides_delete_control(workspace, vk_sources, monkeypatch):
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    raw_id = await _raw(workspace.tenants[0].id, source_id)
    task_id = await _task(workspace, source_id)
    await _run(workspace, task_id, source_id, raw_id)
    non_collect_only_plan = {
        "version": 1,
        "dry_run": True,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": source_id, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "cached",
                "operation": "social.cached",
                "bindings": ["vk"],
                "window": {"type": "rolling", "days": 7},
            }
        ],
    }
    with workspace.scope():
        current = await api.get_task(task_id)
        await api.publish_plan(PlanPublication(plan=non_collect_only_plan, expected_version=current.version), task_id)
        view = await task_results_payload(task_id)
        assert view["mode"] == "collection"
        assert view["collected_items"]
        assert view["task"]["is_collect_only"] is False
        assert view["can_delete_results"] is False


async def test_per_item_analysis_and_collected_deletion_preserves_siblings(workspace, vk_sources, monkeypatch):
    from app.models import Source
    from app.services.ai.analyzer import AIAnalyzer

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    task_id = await _task(workspace, source_id, analysis=True)
    with workspace.scope():
        admitted1 = await api.run_task(task_id, "single-analysis-1")
    raw1 = await _raw(workspace.tenants[0].id, source_id, suffix="post-a", run_id=admitted1.job_id)
    with workspace.scope():
        source = await Source.objects.get(id=source_id)
        ana1 = await AIAnalyzer()._save_analysis(
            analysis_results={
                "text_analysis": {"parsed": {"is_meaningful": True, "analysis_summary": "First conclusion"}}
            },
            unified_summary={
                "analysis_summary": "First conclusion",
                "post_evidence": [{"content_hash": "post-a", "external_id": "post-a"}],
            },
            source=source,
            content_stats={},
            platform_name="vk",
            analysis_fingerprint="single-ana-1",
            producer_job_id=admitted1.job_id,
        )
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, admitted1.job_id, with_for_update=True)
        job.status = "done"
        await project_job_status(session, workspace.tenants[0].id, admitted1.run_id, admitted1.job_id, "done")
        run = await session.get(TaskRun, admitted1.run_id)
        run.result = {
            "artifacts": {
                "analyze": [{"kind": "analysis", "id": ana1.id, "source_ids": [source_id]}],
                "collect": [{"kind": "collected", "id": raw1, "source_ids": [source_id]}],
            }
        }
    with workspace.scope():
        admitted2 = await api.run_task(task_id, "single-analysis-2")
    raw2 = await _raw(workspace.tenants[0].id, source_id, suffix="post-b", run_id=admitted2.job_id)
    with workspace.scope():
        source = await Source.objects.get(id=source_id)
        ana2 = await AIAnalyzer()._save_analysis(
            analysis_results={
                "text_analysis": {"parsed": {"is_meaningful": True, "analysis_summary": "Second conclusion"}}
            },
            unified_summary={
                "analysis_summary": "Second conclusion",
                "post_evidence": [{"content_hash": "post-b", "external_id": "post-b"}],
            },
            source=source,
            content_stats={},
            platform_name="vk",
            analysis_fingerprint="single-ana-2",
            producer_job_id=admitted2.job_id,
        )
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, admitted2.job_id, with_for_update=True)
        job.status = "done"
        await project_job_status(session, workspace.tenants[0].id, admitted2.run_id, admitted2.job_id, "done")
        run = await session.get(TaskRun, admitted2.run_id)
        run.result = {
            "artifacts": {
                "analyze": [{"kind": "analysis", "id": ana2.id, "source_ids": [source_id]}],
                "collect": [{"kind": "collected", "id": raw2, "source_ids": [source_id]}],
            }
        }
    with workspace.scope():
        before = await task_results_payload(task_id)
        assert before["can_delete_analysis"] is True
        assert before["can_delete_collected"] is True
        assert {c["id"] for c in before["conclusions"]} == {ana1.id, ana2.id}

        # Delete only raw1 from an analysis task — raw2 and both analyses stay visible.
        res_post = await delete_task_results(task_id, "collected", item_id=raw1)
        assert res_post == {"removed": 1, "deleted": 1, "retained_shared": 0}
        mid = await task_results_payload(task_id)
        all_post_ids = {p.get("id") for c in mid["conclusions"] for p in c["raw_posts"]}
        assert raw1 not in all_post_ids and raw2 in all_post_ids

        # Delete only ana1 — ana2 stays intact.
        res_ana = await delete_task_results(task_id, "analysis", item_id=ana1.id)
        assert res_ana == {"removed": 1, "deleted": 1, "retained_shared": 0}
        after = await task_results_payload(task_id)
        assert [c["id"] for c in after["conclusions"]] == [ana2.id]
    async with async_session_maker() as session:
        tombstone = await session.get(CollectedItem, raw1)
        assert tombstone is not None and tombstone.text is None and tombstone.selection_status == "deleted"
        assert await session.get(CollectedItem, raw2) is not None
        assert await session.get(AIAnalytics, ana1.id) is None
        assert await session.get(AIAnalytics, ana2.id) is not None


async def test_manager_can_delete_analysis_and_collected_results(workspace, vk_sources, monkeypatch):
    from types import SimpleNamespace
    from urllib.parse import urlencode

    from fastapi import HTTPException
    from starlette.requests import Request

    from app.admin.csrf import CSRFTokenManager
    from app.core.permissions import permission_scope, workspace_grants
    from app.web.task_surface import task_results_delete

    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    source_id, _ = vk_sources
    task_id = await _task(workspace, source_id)
    with workspace.scope():
        admitted = await api.run_task(task_id, "manager-delete")
    raw_id = await _raw(workspace.tenants[0].id, source_id, suffix="mgr-1", run_id=admitted.job_id)
    await _run(workspace, task_id, source_id, raw_id, admitted=admitted)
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
        with permission_scope(workspace.user, member_grants=workspace_grants("viewer")):
            viewer_view = await task_results_payload(task_id)
            assert viewer_view["can_delete_analysis"] is False and viewer_view["can_delete_collected"] is False
            with pytest.raises(HTTPException) as err:
                await task_results_delete(
                    request_form(_csrf=csrf.generate_token(), kind="collected", item_id=str(raw_id), confirm="yes"),
                    task_id,
                )
            assert err.value.status_code == 403

        with permission_scope(workspace.user, member_grants=workspace_grants("manager")):
            mgr_view = await task_results_payload(task_id)
            assert mgr_view["can_delete_analysis"] is True and mgr_view["can_delete_collected"] is True
            resp = await task_results_delete(
                request_form(_csrf=csrf.generate_token(), kind="collected", item_id=str(raw_id), confirm="yes"),
                task_id,
            )
            assert resp.status_code == 200
            assert not (await task_results_payload(task_id))["collected_items"]
