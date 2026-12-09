"""Real PostgreSQL: P22-T57 saved reaction people and same-run saved comments.

Covers exact tenant/source/post/platform/lane matching for reaction people,
same run/source/parent association for saved comments, denied-source
fail-closed behaviour and invalid actor URLs. No mocks of the module under
test: rows are stored in the isolated test schema and read back through the
real ``task_results_payload`` projection.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from app.api.v2 import tasks as api
from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentScenario, AIAnalytics, CollectedItem, CollectionCandidate, Job, Platform, Source
from app.models.planner import TaskRun
from app.schemas.work_tasks import PlanPublication, WorkTaskCreate
from app.services.task_run_worker import project_job_status
from app.services.workspace.task_results_view import task_results_payload
from app.types import ActionType, PlatformType, SourceType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]

POST_A = "p22t57-post-a"
POST_B = "p22t57-post-b"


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


def _post(conclusion, external_id):
    return next(p for p in conclusion["raw_posts"] if p.get("external_id") == external_id)


def _analytics(tenant_id, source_id, day, fingerprint, title, evidence, ts):
    return AIAnalytics(
        tenant_id=tenant_id,
        source_id=source_id,
        analysis_date=day,
        analysis_fingerprint=fingerprint,
        summary_data={
            "analysis_title": title,
            "analysis_summary": title,
            "main_topics": [title],
            "post_evidence": evidence,
            "analysis_metadata": {"analysis_timestamp": ts},
        },
    )


async def test_engagement_db_exact_matching_and_denied_source(workspace, vk_sources, monkeypatch):
    require_isolated_schema()
    monkeypatch.setattr(settings, "PERSONAL_BILLING_ENABLED", False)
    own_source, foreign_source = vk_sources
    tenant_id = workspace.tenants[0].id
    foreign_tenant_id = workspace.tenants[1].id

    t1 = datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 2, 9, 0, tzinfo=timezone.utc)

    def item(ext, source, published, text, **kw):
        return CollectedItem(
            tenant_id=kw.pop("tenant_id", tenant_id),
            source_id=source,
            external_id=ext,
            content_hash=f"p22t57-hash-{ext}",
            platform="vk",
            published_at=published,
            text=text,
            **kw,
        )

    async with async_session_maker() as session, session.begin():
        scenario = AgentScenario(tenant_id=tenant_id, name="P22-T57 DB scenario", base_prompt="Analyze synthetic posts")
        session.add(scenario)
        await session.flush()
        scenario_id = scenario.id

        platform_id = await session.scalar(select(Platform.id).where(Platform.platform_type == PlatformType.VK))
        extra_source = Source(
            tenant_id=tenant_id,
            platform_id=platform_id,
            name="Synthetic VK extra source",
            external_id="202",
            source_type=SourceType.GROUP,
            params={},
            is_active=True,
        )
        session.add(extra_source)
        await session.flush()
        extra_source_id = extra_source.id

        post_a = item(
            POST_A,
            own_source,
            datetime(2026, 4, 1, 8, 30, tzinfo=timezone.utc),
            "Пост A\nСодержимое A",
            permalink="https://vk.com/wall-101_a",
            author={"name": "Автор A"},
        )
        post_b = item(
            POST_B,
            own_source,
            datetime(2026, 4, 2, 8, 30, tzinfo=timezone.utc),
            "Пост B\nСодержимое B",
            permalink="https://vk.com/wall-101_b",
            author={"name": "Автор B"},
        )
        # Run-1 comments on A (newest first: c_a1 then c_a0), plus mismatches.
        c_a0 = item(
            "p22t57-c-a0",
            own_source,
            datetime(2026, 4, 1, 8, 40, tzinfo=timezone.utc),
            "Комментарий A0 run1",
            content_type="comment",
            parent_external_id=POST_A,
        )
        c_a1 = item(
            "p22t57-c-a1",
            own_source,
            datetime(2026, 4, 1, 8, 50, tzinfo=timezone.utc),
            "Комментарий A1 run1",
            content_type="comment",
            parent_external_id=POST_A,
        )
        c_wrong_parent = item(
            "p22t57-c-wrong-parent",
            own_source,
            datetime(2026, 4, 1, 8, 55, tzinfo=timezone.utc),
            "Комментарий без родителя",
            content_type="comment",
            parent_external_id="p22t57-post-absent",
        )
        c_wrong_source = item(
            "p22t57-c-wrong-source",
            extra_source_id,
            datetime(2026, 4, 1, 8, 56, tzinfo=timezone.utc),
            "Комментарий чужого источника",
            content_type="comment",
            parent_external_id=POST_A,
        )
        c_not_comment = item(
            "p22t57-c-not-comment",
            own_source,
            datetime(2026, 4, 1, 8, 57, tzinfo=timezone.utc),
            "Публикация с родителем",
            content_type="post",
            parent_external_id=POST_A,
        )
        # Run-2 comments: A gets its own run-2 comment, B gets its comment.
        c_a2 = item(
            "p22t57-c-a2",
            own_source,
            datetime(2026, 4, 2, 8, 40, tzinfo=timezone.utc),
            "Комментарий A2 run2",
            content_type="comment",
            parent_external_id=POST_A,
        )
        c_b1 = item(
            "p22t57-c-b1",
            own_source,
            datetime(2026, 4, 2, 8, 45, tzinfo=timezone.utc),
            "Комментарий B1 run2",
            content_type="comment",
            parent_external_id=POST_B,
        )
        session.add_all([post_a, post_b, c_a0, c_a1, c_wrong_parent, c_wrong_source, c_not_comment, c_a2, c_b1])
        await session.flush()
        ids = {
            name: row.id
            for name, row in [
                ("post_a", post_a),
                ("post_b", post_b),
                ("c_a0", c_a0),
                ("c_a1", c_a1),
                ("c_wrong_parent", c_wrong_parent),
                ("c_wrong_source", c_wrong_source),
                ("c_not_comment", c_not_comment),
                ("c_a2", c_a2),
                ("c_b1", c_b1),
            ]
        }

        def person(
            ext,
            name,
            url,
            *,
            post=POST_A,
            lane="likes",
            tenant=tenant_id,
            source=None,
            platform="vk",
            discovered_by="collection",
            kind="person",
        ):
            return CollectionCandidate(
                tenant_id=tenant,
                platform=platform,
                kind=kind,
                external_id=ext,
                name=name,
                url=url,
                source_id=own_source if source is None else source,
                discovered_by=discovered_by,
                evidence={"post_external_id": post, "lane": lane},
            )

        session.add_all(
            [
                person("p22t57-user-like", "Анна Лайк", "https://vk.com/id_like"),
                person("p22t57-user-repost", "Борис Репост", "https://vk.com/id_repost", lane="reposts"),
                person("p22t57-user-badurl", "Вера Битая Ссылка", "javascript:alert(1)"),
                person("p22t57-user-post-b", "Кира Пост Б", "https://vk.com/id_b", post=POST_B),
                person("p22t57-user-wrong-post", "Гриша Чужой Пост", "https://vk.com/id_wp", post="p22t57-post-absent"),
                person("p22t57-user-wrong-lane", "Даша Не Тот Лейн", "https://vk.com/id_wl", lane="comments"),
                person(
                    "p22t57-user-wrong-platform", "Елена Не Та Платформа", "https://t.me/id_wf", platform="telegram"
                ),
                person(
                    "p22t57-user-wrong-source", "Женя Не Тот Источник", "https://vk.com/id_ws", source=extra_source_id
                ),
                person(
                    "p22t57-user-foreign-source",
                    "Мила Чужой Источник Тенанта",
                    "https://vk.com/id_fs",
                    source=foreign_source,
                ),
                person(
                    "p22t57-user-wrong-tenant", "Зоя Не Тот Тенант", "https://vk.com/id_wt", tenant=foreign_tenant_id
                ),
                person("p22t57-user-wrong-path", "Иван Не Тот Путь", "https://vk.com/id_wpath", discovered_by="search"),
            ]
        )
        await session.flush()

        ev_a = {
            "source_id": own_source,
            "external_id": POST_A,
            "content_hash": "p22t57-hash-p22t57-post-a",
            "permalink": "https://vk.com/wall-101_a",
        }
        ev_b = {
            "source_id": own_source,
            "external_id": POST_B,
            "content_hash": "p22t57-hash-p22t57-post-b",
            "permalink": "https://vk.com/wall-101_b",
        }
        ana_old = _analytics(
            tenant_id, own_source, date(2026, 4, 1), "p22-t57-ana-old", "Вывод A1", [ev_a], "2026-04-01T09:05:00Z"
        )
        ana_new = _analytics(
            tenant_id, own_source, date(2026, 4, 2), "p22-t57-ana-new", "Вывод A2", [ev_a, ev_b], "2026-04-02T09:05:00Z"
        )
        session.add_all([ana_old, ana_new])
        await session.flush()
        ana_old_id, ana_new_id = ana_old.id, ana_new.id

    plan = {
        "version": 1,
        "dry_run": True,
        "bindings": [
            {"name": "vk", "capability": "vk.posts.read", "resource_id": own_source, "vk_access": {"mode": "api"}},
            {
                "name": "vk_extra",
                "capability": "vk.posts.read",
                "resource_id": extra_source_id,
                "vk_access": {"mode": "api"},
            },
        ],
        "steps": [
            {
                "name": "collect",
                "operation": "social.collect",
                "bindings": ["vk", "vk_extra"],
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

    def ref(kind, row_id, source):
        return {"kind": kind, "id": row_id, "source_ids": [source]}

    with workspace.scope():
        task = await api.create_task(WorkTaskCreate(title="P22-T57 DB engagement task"))
        await api.publish_plan(PlanPublication(plan=plan, expected_version=task.version), task.id)
        run1 = await api.run_task(task.id, "p22-t57-eng-run-1")

    await _complete_run(
        tenant_id,
        run1.run_id,
        run1.job_id,
        effective_at=t1,
        result={
            "artifacts": {
                "collect": [
                    ref("collected", ids["post_a"], own_source),
                    ref("collected", ids["c_a0"], own_source),
                    ref("collected", ids["c_a1"], own_source),
                    ref("collected", ids["c_wrong_parent"], own_source),
                    ref("collected", ids["c_wrong_source"], extra_source_id),
                    ref("collected", ids["c_not_comment"], own_source),
                ],
                "analyze": [ref("analysis", ana_old_id, own_source)],
            }
        },
    )

    with workspace.scope():
        run2 = await api.run_task(task.id, "p22-t57-eng-run-2")

    await _complete_run(
        tenant_id,
        run2.run_id,
        run2.job_id,
        effective_at=t2,
        result={
            "artifacts": {
                "collect": [
                    ref("collected", ids["post_a"], own_source),
                    ref("collected", ids["post_b"], own_source),
                    ref("collected", ids["c_a2"], own_source),
                    ref("collected", ids["c_b1"], own_source),
                ],
                "analyze": [ref("analysis", ana_new_id, own_source)],
            }
        },
    )

    with workspace.scope():
        # Legacy sort=asc is ignored: the contract is always newest-first.
        payload = await task_results_payload(task.id, sort="asc")

    assert payload["sort"] == "desc"
    assert [c["id"] for c in payload["conclusions"]] == [ana_new_id, ana_old_id]
    conclusion_new, conclusion_old = payload["conclusions"]
    post_a_old = _post(conclusion_old, POST_A)
    post_a_new = _post(conclusion_new, POST_A)
    post_b_new = _post(conclusion_new, POST_B)

    # Reaction people: exact tenant/source/post/platform/lane matching.
    people_a = {p["name"]: p for p in post_a_old["reaction_people"]}
    assert set(people_a) == {"Анна Лайк", "Борис Репост", "Вера Битая Ссылка"}
    assert people_a["Анна Лайк"]["label"] == "Нравится"
    assert people_a["Анна Лайк"]["url"] == "https://vk.com/id_like"
    assert people_a["Борис Репост"]["label"] == "Репост"
    assert people_a["Борис Репост"]["url"] == "https://vk.com/id_repost"
    # Invalid actor URL is dropped, the saved person stays.
    assert people_a["Вера Битая Ссылка"]["url"] is None
    assert {p["name"]: p for p in post_a_new["reaction_people"]}.keys() == set(people_a)
    assert [p["name"] for p in post_b_new["reaction_people"]] == ["Кира Пост Б"]
    for forbidden in (
        "Гриша Чужой Пост",
        "Даша Не Тот Лейн",
        "Елена Не Та Платформа",
        "Женя Не Тот Источник",
        "Мила Чужой Источник Тенанта",
        "Зоя Не Тот Тенант",
        "Иван Не Тот Путь",
    ):
        assert forbidden not in repr(payload)

    # Saved comments: same run, same source, same parent only; newest first.
    assert [c["id"] for c in post_a_old["saved_comments"]] == [ids["c_a1"], ids["c_a0"]]
    assert [c["id"] for c in post_a_new["saved_comments"]] == [ids["c_a2"]]
    assert [c["id"] for c in post_b_new["saved_comments"]] == [ids["c_b1"]]
    saved_ids = {c["id"] for post in (post_a_old, post_a_new, post_b_new) for c in post["saved_comments"]}
    assert saved_ids == {ids["c_a0"], ids["c_a1"], ids["c_a2"], ids["c_b1"]}
    for forbidden in ("Комментарий без родителя", "Комментарий чужого источника"):
        assert forbidden not in repr(post_a_old["saved_comments"])
        assert forbidden not in repr(post_a_new["saved_comments"])

    # Denied source fails closed: no posts, conclusions or engagement leak.
    owner_grants = workspace_grants("owner")
    with workspace.scope(grants=owner_grants - {("source", ActionType.VIEW)}):
        denied = await task_results_payload(task.id, sort="asc")
    assert denied["conclusions"] == []
    assert denied["collected_items"] == []
    assert denied["has_denied_artifacts"] is True
    for forbidden in ("Анна Лайк", "Борис Репост", "Комментарий A1 run1", "Комментарий A2 run2"):
        assert forbidden not in repr(denied)
