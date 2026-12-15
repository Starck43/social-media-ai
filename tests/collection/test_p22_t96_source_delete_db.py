"""Serialized synthetic PostgreSQL only. No external actions, no production data."""

from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.agent.toolset.sources import preview_source_delete, source_delete
from app.api.v1.endpoints.sources import delete_source as api_delete
from app.core.access_catalog import workspace_grants
from app.core.database import async_session_maker
from app.models import AIAnalytics, CollectedItem, Source
from app.models.planner import TaskPlanBinding, TaskPlanRevision, TaskRun
from app.services.planner.canonical_tasks import CreateTask, task_service
from app.services.task_execution_plans import execution_plan_service
from app.types import SourceType
from tests.jobs.test_p22_t03_execution_plan_db import _vk_collect

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _replacement(tenant, original):
    async with async_session_maker() as db, db.begin():
        current = await db.get(Source, original)
        replacement = Source(
            tenant_id=tenant,
            platform_id=current.platform_id,
            name="Replacement",
            external_id="102",
            source_type=SourceType.GROUP,
            is_active=True,
        )
        db.add(replacement)
        await db.flush()
        return replacement.id


async def test_unused_source_confirmation_is_fresh_and_cascades_only_owned_analytics(workspace, vk_sources):
    tenant = workspace.tenants[0].id
    source, foreign = vk_sources
    with workspace.scope():
        original = await preview_source_delete(source)
        assert await source_delete(foreign, original["confirmation"]) == {
            "code": "source_not_found",
            "error": "Источник не найден",
        }
        assert (await source_delete(source))["code"] == "source_delete_review_required"
        async with async_session_maker() as db, db.begin():
            analysis = AIAnalytics(tenant_id=tenant, source_id=source, summary_data={"synthetic": True})
            collected = CollectedItem(tenant_id=tenant, source_id=source, content_hash="c" * 64)
            db.add_all([analysis, collected])
            await db.flush()
        assert (await source_delete(source, original["confirmation"]))["code"] == "source_delete_review_required"
        fresh = await preview_source_delete(source)
        assert "аналитики: 1" in fresh["message"]
        with workspace.scope(grants=workspace_grants("viewer")), pytest.raises(PermissionError):
            await source_delete(source, fresh["confirmation"])
        async with async_session_maker() as db:
            assert await db.get(Source, source)
            assert await db.get(AIAnalytics, analysis.id)
        assert (await source_delete(source, fresh["confirmation"]))["status"] == "deleted"
        assert (await source_delete(source, fresh["confirmation"]))["code"] == "source_not_found"
        async with async_session_maker() as db:
            assert await db.get(Source, source) is None
            assert await db.get(AIAnalytics, analysis.id) is None
            assert (await db.get(CollectedItem, collected.id)).source_id == source
    with workspace.scope(1):
        assert await Source.objects.get(id=foreign)


async def test_two_current_plans_refuse_then_two_historical_links_detach_only_after_new_consent(workspace, vk_sources):
    tenant = workspace.tenants[0].id
    source = vk_sources[0]
    with workspace.scope():
        original = await preview_source_delete(source)
        replacement = await _replacement(tenant, source)
        plans = {}
        for tag in ("private-reader-A", "private-reader-B"):
            task = await task_service.create(CreateTask(title=tag))
            plans[task.id] = await execution_plan_service.publish(task.id, task.version, _vk_collect(source))
        before = await preview_source_delete(source)
        assert before["code"] == "source_in_task_plan"
        assert "задач: 2" in before["error"] and "private-reader" not in repr(before)
        assert await source_delete(source, original["confirmation"]) == before
        with pytest.raises(HTTPException) as hold:
            await api_delete(source, _user=workspace.user)
        assert hold.value.status_code == 409 and hold.value.detail == {"error": "source_in_task_plan", "task_ids": []}
        for index, (task_id, plan) in enumerate(plans.items()):
            await execution_plan_service.publish(task_id, plan.task_version, _vk_collect(replacement))
            if index == 0:
                assert "задач: 1" in (await preview_source_delete(source))["error"]
        assert (await source_delete(source, original["confirmation"]))["code"] == "source_delete_review_required"
        fresh = await preview_source_delete(source)
        assert "ссылки: 2" in fresh["message"]
        assert (await source_delete(source, fresh["confirmation"]))["status"] == "deleted"
        async with async_session_maker() as db:
            assert await db.get(Source, source) is None
            assert await db.get(Source, replacement)
            revisions = list(
                await db.scalars(select(TaskPlanRevision).where(TaskPlanRevision.task_id.in_(list(plans))))
            )
            bindings = list(await db.scalars(select(TaskPlanBinding).where(TaskPlanBinding.task_id.in_(list(plans)))))
            assert len(revisions) == len(bindings) == 4
            for binding in bindings:
                expected = None if binding.revision == plans[binding.task_id].revision else replacement
                assert binding.source_id == expected


async def test_cited_history_even_outside_current_binding_holds_before_cascade(workspace, vk_sources):
    source, tenant = vk_sources[0], workspace.tenants[0].id
    with workspace.scope():
        stale = await preview_source_delete(source)
        task = await task_service.create(CreateTask(title="Synthetic retained citation"))
        replacement = await _replacement(tenant, source)
        plan = await execution_plan_service.publish(task.id, task.version, _vk_collect(replacement))
        async with async_session_maker() as db, db.begin():
            analysis = AIAnalytics(tenant_id=tenant, source_id=source, summary_data={"synthetic": True})
            db.add(analysis)
            await db.flush()
            evidence = {
                "artifacts": {"analyze_posts": [{"kind": "analysis", "id": analysis.id, "source_ids": [source]}]}
            }
            run = TaskRun(
                tenant_id=tenant,
                task_id=task.id,
                revision=plan.revision,
                manual_actor_id=workspace.user.id,
                request_key="retained",
                fingerprint="a" * 64,
                status="done",
                effective_at=datetime.now(timezone.utc),
                admitted_inputs_encrypted="synthetic",
                result=evidence,
            )
            db.add(run)
            await db.flush()
        assert (await preview_source_delete(source))["code"] == "source_retained_evidence"
        with pytest.raises(HTTPException) as hold:
            await api_delete(source, _user=workspace.user)
        assert hold.value.status_code == 409 and hold.value.detail == {
            "error": "source_retained_evidence",
            "task_ids": [],
        }
        assert (await source_delete(source, stale["confirmation"]))["code"] == "source_retained_evidence"
        async with async_session_maker() as db:
            assert (await db.get(TaskRun, run.id)).result == evidence
            assert await db.get(Source, source)
            assert await db.get(AIAnalytics, analysis.id)
            assert await db.scalar(select(TaskPlanRevision).where(TaskPlanRevision.task_id == task.id))


async def test_private_orphan_is_not_an_unused_shared_source(workspace, vk_sources):
    tenant = workspace.tenants[0].id
    with workspace.scope():
        async with async_session_maker() as db, db.begin():
            shared = await db.get(Source, vk_sources[0])
            private = Source(
                tenant_id=tenant,
                platform_id=shared.platform_id,
                name="Held",
                external_id="held",
                source_type=SourceType.SEARCH,
                lane_private=True,
                is_active=False,
            )
            db.add(private)
            await db.flush()
        assert (await preview_source_delete(private.id))["code"] == "source_quarantined"
        assert (await source_delete(private.id, "bogus"))["code"] == "source_quarantined"
        with pytest.raises(HTTPException) as hold:
            await api_delete(private.id, _user=workspace.user)
        assert hold.value.status_code == 409 and hold.value.detail == {"error": "source_quarantined", "task_ids": []}
        assert await Source.objects.get(id=private.id)
