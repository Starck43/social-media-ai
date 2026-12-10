"""Real PostgreSQL: P22-T62 per-post reaction_people persistence, lazy flags, and VK engagement endpoint guardrails."""

from __future__ import annotations

from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentScenario, AIAnalytics, CollectedItem, Job
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.task_run_worker import project_job_status
from app.services.workspace.task_results_view import fetch_task_post_engagement, task_results_payload
from app.types import ActionType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _complete_run(tenant_id, run_id, job_id, *, effective_at, result) -> None:
    async with async_session_maker() as session, session.begin():
        job = await session.get(Job, job_id, with_for_update=True)
        assert job is not None
        job.status = "done"
        await project_job_status(session, tenant_id, run_id, job_id, "done")
        row = await session.get(TaskRun, run_id)
        assert row is not None
        row.effective_at = effective_at
        row.result = result


async def test_per_post_reaction_people_merge_lazy_flags_and_fetch_guardrails(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    own_source, foreign_source = vk_sources
    tenant_id = workspace.tenants[0].id
    t1 = datetime(2026, 4, 5, 10, 0, tzinfo=timezone.utc)

    post_saved_ext = "101_10"
    post_lazy_ext = "101_20"
    post_zero_ext = "101_30"

    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(
            tenant_id=tenant_id,
            name="P22-T62 Scenario",
            base_prompt="Analyze posts",
            content_types=["posts", "comments", "reactions"],
        )
        session.add(scenario)
        await session.flush()
        scenario_id = scenario.id

        # Two posts where the SAME person liked both (stored in CollectedItem.metrics),
        # plus one post with zero counts and one post missing saved details.
        row_saved = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id=post_saved_ext,
            content_hash="p22t62-hash-10",
            platform="vk",
            published_at=datetime(2026, 4, 5, 9, 0, tzinfo=timezone.utc),
            text="Пост 10",
            metrics={
                "reactions": 5,
                "comments": 1,
                "reaction_people": [{"name": "Общий Лайкер", "url": "https://vk.com/id5", "label": "Нравится"}],
            },
        )
        row_lazy = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id=post_lazy_ext,
            content_hash="p22t62-hash-20",
            platform="vk",
            published_at=datetime(2026, 4, 5, 9, 10, tzinfo=timezone.utc),
            text="Пост 20",
            metrics={"reactions": 80, "comments": 2},
        )
        row_zero = CollectedItem(
            tenant_id=tenant_id,
            source_id=own_source,
            external_id=post_zero_ext,
            content_hash="p22t62-hash-30",
            platform="vk",
            published_at=datetime(2026, 4, 5, 9, 20, tzinfo=timezone.utc),
            text="Пост 30",
            metrics={"reactions": 0, "comments": 0},
        )
        session.add_all([row_saved, row_lazy, row_zero])
        await session.flush()
        ids = {"saved": row_saved.id, "lazy": row_lazy.id, "zero": row_zero.id}

    # Also prove merge_reaction_people updates already-staged CollectedItem inside tenant scope
    with workspace.scope():
        async with async_session_maker() as session, session.begin():
            merged = await CollectedItem.objects.merge_reaction_people(
                session,
                [
                    {
                        "source_id": own_source,
                        "content_type": "post",
                        "external_id": post_saved_ext,
                        "metrics": {
                            "reaction_people": [
                                {"name": "Общий Лайкер", "url": "https://vk.com/id5", "label": "Нравится"},
                                {"name": "Второй Репост", "url": "https://vk.com/id6", "label": "Репост"},
                            ]
                        },
                    }
                ],
            )
            assert merged == 1

    async with async_session_maker() as session, session.begin():
        ana = AIAnalytics(
            tenant_id=tenant_id,
            source_id=own_source,
            analysis_date=date(2026, 4, 5),
            analysis_fingerprint="p22t62-fp",
            summary_data={
                "analysis_title": "Сводка",
                "analysis_summary": "Текст",
                "post_evidence": [
                    {
                        "source_id": own_source,
                        "external_id": post_saved_ext,
                        "content_hash": "p22t62-hash-10",
                        "metrics": {"reactions": 5, "comments": 1},
                    },
                    {
                        "source_id": own_source,
                        "external_id": post_lazy_ext,
                        "content_hash": "p22t62-hash-20",
                        "metrics": {"reactions": 80, "comments": 2},
                    },
                    {
                        "source_id": own_source,
                        "external_id": post_zero_ext,
                        "content_hash": "p22t62-hash-30",
                        "metrics": {"reactions": 0, "comments": 0},
                    },
                ],
                "analysis_metadata": {"analysis_timestamp": "2026-04-05T10:05:00Z"},
            },
        )
        session.add(ana)
        await session.flush()
        ana_id = ana.id

    plan = {
        "version": 1,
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
        task = await api.create_task(WorkTaskCreate(title="P22-T62 DB lazy task"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        run = await api.run_task(task.id, "p22-t62-run-1")

    await _complete_run(
        tenant_id,
        run.run_id,
        run.job_id,
        effective_at=t1,
        result={
            "artifacts": {
                "collect": [
                    {"kind": "collected", "id": ids["saved"], "source_ids": [own_source]},
                    {"kind": "collected", "id": ids["lazy"], "source_ids": [own_source]},
                    {"kind": "collected", "id": ids["zero"], "source_ids": [own_source]},
                ],
                "analyze": [{"kind": "analysis", "id": ana_id, "source_ids": [own_source]}],
            }
        },
    )

    with workspace.scope():
        payload = await task_results_payload(task.id)

    posts_by_ext = {p["external_id"]: p for p in payload["conclusions"][0]["raw_posts"]}
    assert [p["name"] for p in posts_by_ext[post_saved_ext]["reaction_people"]] == ["Общий Лайкер", "Второй Репост"]
    assert posts_by_ext[post_saved_ext]["can_lazy_reactions"] is False
    assert posts_by_ext[post_saved_ext]["can_lazy_comments"] is True

    assert posts_by_ext[post_lazy_ext]["can_lazy_reactions"] is True
    assert posts_by_ext[post_lazy_ext]["can_lazy_comments"] is True

    assert posts_by_ext[post_zero_ext]["can_lazy_reactions"] is False
    assert posts_by_ext[post_zero_ext]["can_lazy_comments"] is False

    # 1. Saved reactions return without calling VK
    with workspace.scope(), patch("app.services.social.vk_client.VKClient._fetch_page") as mock_vk:
        saved_res = await fetch_task_post_engagement(
            task.id, source_id=own_source, external_id=post_saved_ext, kind="reactions"
        )
    mock_vk.assert_not_called()
    assert saved_res["source"] == "saved"
    assert [p["name"] for p in saved_res["items"]] == ["Общий Лайкер", "Второй Репост"]

    # 2. Missing details call VK inside vk_task_access_scope and return live items
    fake_vk_responses = [
        {
            "response": {
                "count": 1,
                "items": [{"id": 77, "first_name": "Мария", "last_name": "Лайк", "screen_name": "maria"}],
            }
        },
        {"response": {"count": 0, "items": []}},
    ]
    with (
        workspace.scope(),
        patch("app.services.social.vk_connections.resolve_selected_token", AsyncMock(return_value="svc-tok")),
        patch("app.services.social.vk_client.VKClient._fetch_page", AsyncMock(side_effect=fake_vk_responses)),
    ):
        live_res = await fetch_task_post_engagement(
            task.id, source_id=own_source, external_id=post_lazy_ext, kind="reactions"
        )
    assert live_res["status"] == "ok"
    assert live_res["source"] == "live"
    assert [p["name"] for p in live_res["items"]] == ["Мария Лайк"]

    # 3. IDOR guard: post not belonging to this task's admitted results raises LookupError (404)
    with workspace.scope(), pytest.raises(LookupError):
        await fetch_task_post_engagement(task.id, source_id=own_source, external_id="101_999999", kind="reactions")
    with workspace.scope(), pytest.raises(LookupError):
        await fetch_task_post_engagement(task.id, source_id=foreign_source, external_id=post_lazy_ext, kind="reactions")

    # 4. Permission guard: revoked source:view fails closed with PermissionError (403)
    owner_grants = workspace_grants("owner")
    with workspace.scope(grants=owner_grants - {("source", ActionType.VIEW)}), pytest.raises(PermissionError):
        await fetch_task_post_engagement(task.id, source_id=own_source, external_id=post_lazy_ext, kind="reactions")
