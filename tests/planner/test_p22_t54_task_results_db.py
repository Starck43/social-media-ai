"""Real PostgreSQL: TaskRun -> AIAnalytics/CollectedItem results projection and authorization."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentScenario, AIAnalytics, CollectedItem, Job, Source
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_run_worker import project_job_status
from app.services.workspace.task_results_view import task_results_payload
from app.types import ActionType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _complete_run(
    tenant_id: int,
    run_id: int,
    job_id: int,
    *,
    effective_at: datetime,
    result: dict,
) -> None:
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, job_id, with_for_update=True)
        assert job is not None
        job.status = "done"
        await project_job_status(session, tenant_id, run_id, job_id, "done")
        row = await session.get(TaskRun, run_id)
        assert row is not None
        row.effective_at = effective_at
        row.result = result


async def test_task_results_db_scenario_projection_newest_first_and_permissions(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    own_source, foreign_source = vk_sources
    tenant_id = workspace.tenants[0].id
    foreign_tenant_id = workspace.tenants[1].id

    t1 = datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 2, 9, 0, tzinfo=timezone.utc)

    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(
            tenant_id=tenant_id,
            name="P22-T54 DB scenario",
            base_prompt="Analyze synthetic posts",
        )
        session.add(scenario)
        await session.flush()

        post_old = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id="p22t54-old",
            content_hash="p22t54-hash-old",
            platform="vk",
            published_at=datetime(2026, 4, 1, 8, 30, tzinfo=timezone.utc),
            text="Заголовок 1\nТекст первого поста",
            attachments=[{"type": "photo", "url": "https://cdn.example.invalid/p1.jpg"}],
            metrics={"likes": 7},
            author={"name": "Автор 1"},
            permalink="https://vk.com/wall-101_1",
        )
        post_new = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id="p22t54-new",
            content_hash="p22t54-hash-new",
            platform="vk",
            published_at=datetime(2026, 4, 2, 8, 30, tzinfo=timezone.utc),
            text="Заголовок 2\nТекст второго поста",
            attachments=[],
            metrics={"likes": 11},
            author={"name": "Автор 2"},
            permalink="https://vk.com/wall-101_2",
        )
        foreign_post = CollectedItem(
            tenant_id=foreign_tenant_id,
            source_id=foreign_source,
            external_id="p22t54-foreign",
            content_hash="p22t54-hash-foreign",
            platform="vk",
            published_at=t2,
            text="Чужой пост\nСекрет другого тенанта",
        )
        session.add_all([post_old, post_new, foreign_post])
        await session.flush()

        ana_old = AIAnalytics(
            tenant_id=tenant_id,
            source_id=own_source,
            analysis_date=date(2026, 4, 1),
            analysis_fingerprint="p22-t54-ana-old",
            summary_data={
                "analysis_title": "Вывод 1",
                "analysis_summary": "Сводка за первый день",
                "main_topics": ["Тема 1"],
                "post_evidence": [
                    {
                        "source_id": own_source,
                        "external_id": "p22t54-old",
                        "content_hash": "p22t54-hash-old",
                        "permalink": "https://vk.com/wall-101_1",
                    }
                ],
                "analysis_metadata": {"analysis_timestamp": "2026-04-01T09:05:00Z"},
            },
        )
        ana_new = AIAnalytics(
            tenant_id=tenant_id,
            source_id=own_source,
            analysis_date=date(2026, 4, 2),
            analysis_fingerprint="p22-t54-ana-new",
            summary_data={
                "analysis_title": "Вывод 2",
                "analysis_summary": "Сводка за второй день",
                "main_topics": ["Тема 2"],
                "post_evidence": [
                    {
                        "source_id": own_source,
                        "external_id": "p22t54-new",
                        "content_hash": "p22t54-hash-new",
                        "permalink": "https://vk.com/wall-101_2",
                    }
                ],
                "analysis_metadata": {"analysis_timestamp": "2026-04-02T09:05:00Z"},
            },
        )
        session.add_all([ana_old, ana_new])
        await session.flush()
        scenario_id = scenario.id
        post_old_id, post_new_id, foreign_post_id = post_old.id, post_new.id, foreign_post.id
        ana_old_id, ana_new_id = ana_old.id, ana_new.id

    plan = {
        "version": 1,
        # This test inserts completed artifacts directly to exercise read
        # projection. Keep admission dry-run so it tests neither included-tariff
        # entitlement nor personal-model payer authorization.
        "dry_run": True,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": own_source, "vk_access": {"mode": "api"}}
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk"],
                "window": {"type": "rolling", "days": 7},
            },
            {
                "name": "analyze",
                "operation": "social.analyze",
                "inputs": {"posts": ["collect"]},
                "scenario_id": scenario_id,
            },
        ],
    }

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="P22-T54 DB scenario task"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        run1 = await api.run_task(task.id, "p22-t54-run-1")

    await _complete_run(
        tenant_id,
        run1.run_id,
        run1.job_id,
        effective_at=t1,
        result={
            "artifacts": {
                "collect": [{"kind": "collected", "id": post_old_id, "source_ids": [own_source]}],
                "analyze": [{"kind": "analysis", "id": ana_old_id, "source_ids": [own_source]}],
            }
        },
    )

    with workspace.scope():
        run2 = await api.run_task(task.id, "p22-t54-run-2")

    await _complete_run(
        tenant_id,
        run2.run_id,
        run2.job_id,
        effective_at=t2,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": post_new_id, "source_ids": [own_source]},
                    {"kind": "collected", "id": foreign_post_id, "source_ids": [foreign_source]},
                ],
                "analyze": [{"kind": "analysis", "id": ana_new_id, "source_ids": [own_source]}],
            }
        },
    )

    with workspace.scope():
        asc = await task_results_payload(task.id, sort="asc")
        desc = await task_results_payload(task.id, sort="desc")

    assert asc["mode"] == "analysis"
    assert asc["task"]["has_scenario"] is True
    assert asc["task"]["scenario_name"] == "P22-T54 DB scenario"
    # P22-T57 contract: results are always newest-first; legacy sort=asc is ignored.
    assert asc["sort"] == "desc"
    assert [c["id"] for c in asc["conclusions"]] == [ana_new_id, ana_old_id]
    assert [c["id"] for c in desc["conclusions"]] == [ana_new_id, ana_old_id]
    assert asc["conclusions"][0]["raw_posts"][0]["title"] == "Заголовок 2"
    assert asc["conclusions"][0]["raw_posts"][0]["media_urls"] == []
    assert asc["conclusions"][1]["raw_posts"][0]["title"] == "Заголовок 1"
    assert asc["conclusions"][1]["raw_posts"][0]["media_urls"] == ["https://cdn.example.invalid/p1.jpg"]
    assert asc["has_denied_artifacts"] is True
    assert all(item.get("id") != foreign_post_id for item in asc["collected_items"])
    assert "Секрет другого тенанта" not in repr(asc)

    owner_grants = workspace_grants("owner")
    with workspace.scope(grants=owner_grants - {("aianalytics", ActionType.VIEW)}):
        no_analytics = await task_results_payload(task.id, sort="asc")
    assert no_analytics["conclusions"] == []
    assert no_analytics["has_denied_artifacts"] is True
    assert [p["id"] for p in no_analytics["collected_items"]] == [post_new_id, post_old_id]

    with workspace.scope(grants=owner_grants - {("source", ActionType.VIEW)}):
        no_source = await task_results_payload(task.id, sort="asc")
    assert no_source["conclusions"] == []
    assert no_source["collected_items"] == []
    assert no_source["has_denied_artifacts"] is True

    with workspace.scope(1), pytest.raises(PlannerUnavailable):
        await task_results_payload(task.id, sort="asc")

    with workspace.scope(grants=set()), pytest.raises(PermissionError):
        await task_results_payload(task.id, sort="asc")


async def test_task_results_db_collect_only_dedup_and_revoked_source_fail_closed(workspace, vk_sources):
    require_isolated_schema()
    own_source, _ = vk_sources
    tenant_id = workspace.tenants[0].id

    t1 = datetime(2026, 4, 3, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 4, 9, 0, tzinfo=timezone.utc)

    async with async_session_maker() as session, session.begin():
        p1 = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id="p22t54-c1",
            content_hash="p22t54-ch1",
            platform="vk",
            published_at=datetime(2026, 4, 3, 8, 0, tzinfo=timezone.utc),
            text="Пост 1\nСодержимое 1",
        )
        p2 = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id="p22t54-c2",
            content_hash="p22t54-ch2",
            platform="vk",
            published_at=datetime(2026, 4, 4, 8, 0, tzinfo=timezone.utc),
            text="Пост 2\nСодержимое 2",
        )
        session.add_all([p1, p2])
        await session.flush()
        p1_id, p2_id = p1.id, p2.id

    plan = {
        "version": 1,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": own_source, "vk_access": {"mode": "api"}}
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

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="P22-T54 DB collect-only task"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        run1 = await api.run_task(task.id, "p22-t54-collect-1")

    await _complete_run(
        tenant_id,
        run1.run_id,
        run1.job_id,
        effective_at=t1,
        result={"artifacts": {"collect": [{"kind": "collected", "id": p1_id, "source_ids": [own_source]}]}},
    )

    with workspace.scope():
        run2 = await api.run_task(task.id, "p22-t54-collect-2")

    await _complete_run(
        tenant_id,
        run2.run_id,
        run2.job_id,
        effective_at=t2,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": p1_id, "source_ids": [own_source]},
                    {"kind": "collected", "id": p2_id, "source_ids": [own_source]},
                ]
            }
        },
    )

    with workspace.scope():
        payload = await task_results_payload(task.id, sort="asc")
    assert payload["mode"] == "collection"
    assert payload["task"]["is_collect_only"] is True
    assert [item["id"] for item in payload["collected_items"]] == [p2_id, p1_id]
    assert payload["has_denied_artifacts"] is False

    # Revoking source availability fails closed on existing run artifacts.
    async with async_session_maker() as session, session.begin():
        src = await session.scalar(select(Source).where(Source.id == own_source))
        assert src is not None
        src.is_active = False

    with workspace.scope():
        revoked = await task_results_payload(task.id, sort="asc")
    assert revoked["collected_items"] == []
    assert revoked["has_denied_artifacts"] is True
