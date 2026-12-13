"""P22-T18 on PostgreSQL: predicate paging, local-day boundaries and the window."""

import json
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.core.database import async_session_maker
from app.core.pii import encrypt_pii
from app.models.planner import TaskDecision, TaskDecisionLink, TaskRun, TaskTrigger
from app.models.planner.execution_plan import TaskPlanRevision
from app.services.planner.canonical_tasks import CreateTask, UpdateTask, task_service
from app.services.workspace.task_queries import day_bounds, scheduled_in_range, task_page
from app.services.workspace.task_run_window import run_window
from app.types import ActionType
from tests.support.schema_guard import require_isolated_schema

pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)
pytestmark = [pytest.mark.tenancy, pytest.mark.asyncio]


async def _create(workspace, title, **values):
    with workspace.scope():
        return await task_service.create(CreateTask(title=title, **values))


async def _decision(workspace, task, *, outcome, expires_in=3600):
    async with async_session_maker() as session, session.begin():
        row = TaskDecision(
            tenant_id=workspace.tenants[0].id,
            task_id=task.id,
            task_version=task.version,
            reviewer_id=workspace.user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in),
            reason="synthetic review",
            outcome=outcome,
            decided_at=datetime.now(timezone.utc) if outcome else None,
        )
        session.add(row)
        await session.flush()
        if outcome:
            session.add(
                TaskDecisionLink(
                    tenant_id=workspace.tenants[0].id,
                    task_id=task.id,
                    source="document",
                    source_id=uuid4().int % 1_000_000,
                )
            )


async def _run(workspace, task, *, status, when, result=None, revision=1):
    async with async_session_maker() as session, session.begin():
        if await session.get(TaskPlanRevision, (workspace.tenants[0].id, task.id, revision)) is None:
            session.add(
                TaskPlanRevision(
                    tenant_id=workspace.tenants[0].id,
                    task_id=task.id,
                    revision=revision,
                    scheduled_principal_id=workspace.user.id,
                    definition_encrypted=encrypt_pii(
                        json.dumps(
                            {
                                "plan": {"version": 1, "steps": [{"operation": "mail.read_headers", "scenario_id": 7}]},
                                "methodology": {"scenarios": {"7": {"name": "Разбор почты"}}},
                            }
                        )
                    ),
                )
            )
        run = TaskRun(
            tenant_id=workspace.tenants[0].id,
            task_id=task.id,
            revision=revision,
            trigger_id=None,
            occurrence_at=None,
            manual_actor_id=workspace.user.id,
            request_key=uuid4().hex,
            fingerprint=uuid4().hex,
            principal_id=workspace.user.id,
            payer_user_id=workspace.user.id,
            job_id=None,
            status=status,
            effective_at=when,
            admitted_inputs_encrypted="synthetic",
            checkpoint_encrypted=None,
            result=result,
        )
        session.add(run)
        await session.flush()
        return run.id


async def test_overlapping_filters_page_without_leaking_non_matching_rows(workspace):
    require_isolated_schema()
    today, _, _ = day_bounds(workspace.tenants[0].timezone or "UTC")
    outdated = await _create(
        workspace, "Synthetic overdue important", due_date=today - timedelta(days=1), priority="high"
    )
    await _create(workspace, "Synthetic overdue normal", due_date=today - timedelta(days=1))
    await _create(workspace, "Synthetic important only", priority="critical")
    await _create(workspace, "Synthetic plain", priority="low")

    with workspace.scope():
        first = await task_page(scope="mine", filters=("overdue",), limit=1)
        second = await task_page(scope="mine", filters=("overdue",), limit=1, before_id=first["next_before_id"])

    assert first["next_before_id"] is not None
    ids = [item["id"] for item in first["items"] + second["items"]]
    assert outdated.id in ids
    assert len(ids) == len(set(ids)) == 2, "each page holds matching rows only, without duplicates"
    with workspace.scope():
        overlapping = await task_page(scope="mine", filters=("overdue", "important"), limit=10)
    assert [item["id"] for item in overlapping["items"]] == [outdated.id]
    assert overlapping["labels"] == ["Просроченные", "Важные"]


async def test_scope_and_filters_remain_independent_axes(workspace):
    require_isolated_schema()
    today, _, _ = day_bounds(workspace.tenants[0].timezone or "UTC")
    own = await _create(workspace, "Synthetic own important", priority="high")
    shared = await _create(workspace, "Synthetic team overdue", due_date=today - timedelta(days=1), visibility="shared")

    with workspace.scope():
        mine = await task_page(scope="mine", filters=("overdue",), limit=10)
        team = await task_page(scope="team", filters=("overdue",), limit=10)
        mine_all = await task_page(scope="mine", filters=(), limit=10)
        team_all = await task_page(scope="team", filters=(), limit=10)

    # A private own task never appears in the team view; the shared overdue one
    # does appear there, while ownership keeps it in «Мои» as well.
    assert own.id in [item["id"] for item in mine_all["items"]]
    assert own.id not in [item["id"] for item in team_all["items"]]
    assert shared.id in [item["id"] for item in team["items"]]
    assert shared.id in [item["id"] for item in mine["items"]]


async def test_local_midnight_splits_today_and_overdue(workspace):
    require_isolated_schema()
    # 23:30 UTC on the 26th is already the 27th in Moscow: local-day boundaries.
    instant = datetime(2026, 11, 26, 23, 30, tzinfo=timezone.utc)
    late = await _create(workspace, "Synthetic late night", due_at=instant, timezone="Europe/Moscow")
    yesterday = await _create(workspace, "Synthetic date only", due_date=date(2026, 11, 25))
    now = datetime(2026, 11, 27, 1, 0, tzinfo=timezone.utc)

    with workspace.scope():
        today = await task_page(scope="mine", filters=("today",), limit=10, timezone_name="Europe/Moscow", now=now)
        overdue = await task_page(scope="mine", filters=("overdue",), limit=10, timezone_name="Europe/Moscow", now=now)

    assert late.id in [item["id"] for item in today["items"]]
    assert yesterday.id in [item["id"] for item in overdue["items"]]
    assert yesterday.id not in [item["id"] for item in today["items"]]


async def test_commitment_and_pending_decision_predicates_read_provenance(workspace):
    require_isolated_schema()
    committed = await _create(workspace, "Synthetic approved commitment")
    pending = await _create(workspace, "Synthetic pending review")
    await _decision(workspace, committed, outcome="accepted")
    await _decision(workspace, pending, outcome=None)

    with workspace.scope():
        commitments = await task_page(scope="mine", filters=("commitments",), limit=10)
        waiting = await task_page(scope="mine", filters=("decisions",), limit=10)

    assert [item["id"] for item in commitments["items"]] == [committed.id]
    assert [item["id"] for item in waiting["items"]] == [pending.id]


async def test_pending_schedule_appears_before_any_run_exists(workspace):
    require_isolated_schema()
    task = await _create(workspace, "Synthetic scheduled occurrence")
    async with async_session_maker() as session, session.begin():
        session.add(
            TaskPlanRevision(
                tenant_id=workspace.tenants[0].id,
                task_id=task.id,
                revision=1,
                scheduled_principal_id=workspace.user.id,
                definition_encrypted=encrypt_pii(json.dumps({"plan": {"steps": []}, "methodology": {}})),
            )
        )
        session.add(
            TaskTrigger(
                tenant_id=workspace.tenants[0].id,
                task_id=task.id,
                revision=1,
                principal_id=workspace.user.id,
                cron_expression="0 9 * * *",
                timezone_name="UTC",
                enabled=True,
                next_due_at=datetime(2026, 11, 27, 9, tzinfo=timezone.utc),
            )
        )
    with workspace.scope():
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.VIEW)
            page = await scheduled_in_range(
                session,
                identity,
                start_utc=datetime(2026, 11, 27, tzinfo=timezone.utc),
                end_utc=datetime(2026, 11, 28, tzinfo=timezone.utc),
            )
    assert [item["task_id"] for item in page] == [task.id]
    assert page[0]["next_due_at"] == datetime(2026, 11, 27, 9, tzinfo=timezone.utc)


async def test_completed_today_with_older_deadline_stays_in_today_not_overdue(workspace):
    require_isolated_schema()
    task = await _create(workspace, "Synthetic completed older deadline", due_date=date(2026, 11, 24))
    with workspace.scope():
        completed = await task_service.complete(task.id, task.version)
        done_at = completed.task.completed_at
        today_page = await task_page(scope="mine", filters=("today",), timezone_name="UTC", now=done_at)
        overdue_page = await task_page(scope="mine", filters=("overdue",), timezone_name="UTC", now=done_at)

    assert [item["id"] for item in today_page["items"]] == [task.id]
    assert overdue_page["items"] == []
    assert done_at.date() > date(2026, 11, 24)


async def test_manual_run_preserves_pending_scheduled_occurrence(workspace):
    require_isolated_schema()
    now = datetime(2026, 11, 27, 8, tzinfo=timezone.utc)
    task = await _create(workspace, "Synthetic manual plus schedule")
    async with async_session_maker() as session, session.begin():
        session.add(
            TaskPlanRevision(
                tenant_id=workspace.tenants[0].id,
                task_id=task.id,
                revision=1,
                scheduled_principal_id=workspace.user.id,
                definition_encrypted=encrypt_pii(
                    json.dumps(
                        {
                            "plan": {"version": 1, "steps": [{"operation": "mail.read_headers", "scenario_id": 7}]},
                            "methodology": {"scenarios": {"7": {"name": "Разбор почты"}}},
                        }
                    )
                ),
            )
        )
        session.add(
            TaskTrigger(
                tenant_id=workspace.tenants[0].id,
                task_id=task.id,
                revision=1,
                principal_id=workspace.user.id,
                cron_expression="0 10 * * *",
                timezone_name="UTC",
                enabled=True,
                next_due_at=datetime(2026, 11, 27, 10, tzinfo=timezone.utc),
            )
        )
    await _run(workspace, task, status="done", when=now - timedelta(minutes=15), result=None, revision=1)

    with workspace.scope():
        async with async_session_maker() as session:
            identity = await task_service.action_actor(session, ActionType.VIEW)
            pending = await scheduled_in_range(
                session,
                identity,
                start_utc=datetime(2026, 11, 27, tzinfo=timezone.utc),
                end_utc=datetime(2026, 11, 28, tzinfo=timezone.utc),
            )
        today_page = await task_page(scope=None, filters=("today",), timezone_name="UTC", now=now)
        window_page = await run_window(now=now)

    assert [item["task_id"] for item in pending] == [task.id]
    assert [item["id"] for item in today_page["items"]] == [task.id]
    assert [item["task_id"] for item in window_page["items"]] == [task.id]
    assert window_page["items"][0]["origin"] == "manual"


async def test_rolling_window_keeps_partial_failure_and_unknown_values(workspace):
    require_isolated_schema()
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    first = await _create(workspace, "Synthetic partial run")
    second = await _create(workspace, "Synthetic failed run")
    previous_day = await _create(workspace, "Synthetic previous date run")
    outside = await _create(workspace, "Synthetic old run")
    await _run(
        workspace,
        first,
        status="done",
        when=now - timedelta(hours=2),
        result={"coverage": "partial", "steps": {"collect": {"status": "done", "count": 12}}},
        revision=1,
    )
    async with async_session_maker() as session, session.begin():
        session.add(
            TaskPlanRevision(
                tenant_id=workspace.tenants[0].id,
                task_id=first.id,
                revision=2,
                scheduled_principal_id=workspace.user.id,
                definition_encrypted=encrypt_pii(
                    json.dumps(
                        {
                            "plan": {"version": 1, "steps": [{"operation": "mail.read_headers", "scenario_id": 7}]},
                            "methodology": {"scenarios": {"7": {"name": "Переименованный сценарий"}}},
                        }
                    )
                ),
            )
        )
    await _run(
        workspace,
        second,
        status="failed",
        when=now - timedelta(hours=3),
        result={"coverage": "partial", "code": "read_only", "steps": {"analyze": {"status": "unavailable"}}},
    )
    await _run(workspace, previous_day, status="done", when=now - timedelta(hours=20), result=None)
    await _run(workspace, outside, status="done", when=now - timedelta(hours=25), result=None)

    with workspace.scope():
        page = await run_window(now=now)

    assert [item["task_id"] for item in page["items"]] == [first.id, second.id, previous_day.id]
    partial, failed, prev = page["items"]
    assert partial["outcome"] == "partial" and partial["observed"] == 12
    assert partial["scenario"] == "Разбор почты" and partial["revision"] == 1
    assert partial["href"] == f"/tasks/{first.id}"
    assert failed["outcome"] == "failed" and failed["observed"] is None
    assert failed["code"] == "read_only"
    assert prev["at"].startswith("2026-11-26T")
    assert partial["at"].startswith("2026-11-27T")
    assert page["items"][0]["origin"] == "manual"


async def test_rolling_window_cursor_spans_a_page_boundary(workspace):
    require_isolated_schema()
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    task = await _create(workspace, "Synthetic many runs")
    for offset in (1, 2, 3):
        await _run(workspace, task, status="done", when=now - timedelta(minutes=offset), result=None)

    with workspace.scope():
        head = await run_window(limit=2, now=now)
        tail = await run_window(
            limit=2,
            now=now,
            before_at=head["next_cursor"]["before_at"],
            before_id=head["next_cursor"]["before_id"],
        )

    assert len(head["items"]) == 2 and len(tail["items"]) == 1
    assert head["items"][0]["run_id"] != tail["items"][0]["run_id"]
    assert head["next_cursor"]["before_id"] == head["items"][-1]["run_id"]


async def test_foreign_tenant_runs_never_enter_the_window(workspace):
    require_isolated_schema()
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    own = await _create(workspace, "Synthetic visible run")
    await _run(workspace, own, status="done", when=now - timedelta(hours=1), result=None)

    with workspace.scope(1):
        foreign = await task_service.create(CreateTask(title="Synthetic foreign run"))
        await _run_for_tenant(workspace, foreign, tenant_index=1, when=now - timedelta(hours=1))

    with workspace.scope():
        page = await run_window(now=now)

    assert [item["task_id"] for item in page["items"]] == [own.id]


async def _run_for_tenant(workspace, task, *, tenant_index, when):
    async with async_session_maker() as session, session.begin():
        tenant_id = workspace.tenants[tenant_index].id
        session.add(
            TaskPlanRevision(
                tenant_id=tenant_id,
                task_id=task.id,
                revision=1,
                scheduled_principal_id=workspace.user.id,
                definition_encrypted=encrypt_pii(json.dumps({"plan": {"steps": []}, "methodology": {}})),
            )
        )
        session.add(
            TaskRun(
                tenant_id=tenant_id,
                task_id=task.id,
                revision=1,
                trigger_id=None,
                occurrence_at=None,
                manual_actor_id=workspace.user.id,
                request_key=uuid4().hex,
                fingerprint=uuid4().hex,
                principal_id=workspace.user.id,
                payer_user_id=workspace.user.id,
                job_id=None,
                status="done",
                effective_at=when,
                admitted_inputs_encrypted="synthetic",
                checkpoint_encrypted=None,
                result=None,
            )
        )


async def test_important_pressure_uses_local_today_and_tomorrow(workspace):
    now = datetime(2026, 3, 28, 12, tzinfo=timezone.utc)
    tomorrow = await _create(workspace, "Due tomorrow", due_date=date(2026, 3, 29))
    inside = await _create(workspace, "Last minute", due_at=datetime(2026, 3, 29, 21, 59, tzinfo=timezone.utc))
    await _create(workspace, "Next midnight", due_at=datetime(2026, 3, 29, 22, tzinfo=timezone.utc))
    await _create(workspace, "No deadline")
    with workspace.scope():
        page = await task_page(scope="mine", filters=("important",), timezone_name="Europe/Berlin", now=now)
        assert {item["id"] for item in page["items"]} == {tomorrow.id, inside.id}
        assert all(item["priority"] == "medium" and item["deadline_pressure"] for item in page["items"])
        later = await task_page(
            scope="mine", filters=("important",), timezone_name="Europe/Berlin", now=now + timedelta(days=5)
        )
        assert not later["items"]
