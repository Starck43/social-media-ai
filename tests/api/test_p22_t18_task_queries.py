"""P22-T18: authorized predicates, scheduled occurrences and the rolling window."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.planner.canonical_tasks import CanonicalTaskOut
from app.services.workspace import task_queries as queries
from app.services.workspace import task_run_window as window

__source_only__ = True


class AsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class Rows(list):
    def all(self):
        return list(self)


class FakeSession(AsyncContext):
    def __init__(self, results=None):
        self.results = list(results or [])
        self.statements = []

    def begin(self):
        return AsyncContext()

    async def scalars(self, statement):
        self.statements.append(statement)
        return Rows(self.results.pop(0) if self.results else [])

    async def execute(self, statement):
        self.statements.append(statement)
        return Rows(self.results.pop(0) if self.results else [])

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.results.pop(0) if self.results else None


def _task(task_id=1, **changes):
    values = {
        "id": task_id,
        "title": "Написать отчёт",
        "description": "",
        "assignee_id": None,
        "due_at": None,
        "due_date": None,
        "timezone": "UTC",
        "priority": "medium",
        "status": "todo",
        "version": 3,
        "owner_user_id": 8,
        "category": "",
        "tags": [],
        "contact_id": None,
        "parent_id": None,
        "recurrence": None,
        "series_id": task_id,
        "occurrence_key": "once",
        "recurrence_source": "planner",
        "completed_at": None,
        "visibility": "private",
    }
    values.update(changes)
    return CanonicalTaskOut(**values)


@pytest.mark.asyncio
async def test_calendar_marks_deadline_pending_run_and_event(monkeypatch):
    from datetime import date

    from app.services.workspace import task_surface as surface

    monkeypatch.setattr(surface, "has_permission", lambda *_a: True)
    monkeypatch.setattr(surface, "get_current_user", lambda: object())
    monkeypatch.setattr(surface, "async_session_maker", FakeSession)
    monkeypatch.setattr(surface, "actor_identity", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(
        surface,
        "planner_service",
        NS(
            calendar_range=AsyncMock(
                return_value={
                    "items": [
                        NS(
                            id=1,
                            title="Сдать отчёт",
                            status="todo",
                            recurrence_source="planner",
                            due_date=date(2026, 11, 26),
                            due_at=None,
                        )
                    ],
                    "next_before_id": None,
                }
            )
        ),
    )
    monkeypatch.setattr(
        surface,
        "calendar_service",
        NS(
            events_range=AsyncMock(
                return_value={
                    "state": "available",
                    "complete": True,
                    "items": [{"title": "Встреча", "when": "2026-11-26T10:00+00:00"}],
                }
            )
        ),
    )
    monkeypatch.setattr(surface, "_agent_page", AsyncMock(return_value=([], True)))

    async def pending(session, identity, *, start_utc, end_utc, limit=50):
        return [
            {
                "task_id": 1,
                "title": "Сдать отчёт",
                "next_due_at": datetime(2026, 11, 26, 9, tzinfo=timezone.utc),
            }
        ]

    monkeypatch.setattr("app.services.workspace.task_queries.scheduled_in_range", pending)

    result = await surface.calendar_view(timezone_name="UTC", year=2026, month=11)

    providers = {provider["kind"]: provider["items"] for provider in result["providers"]}
    assert providers["planner"][0]["kind_label"] == "Срок"
    assert providers["planner"][1]["kind"] == "run" and providers["planner"][1]["kind_label"] == "Запуск"
    assert providers["event"][0]["kind_label"] == "Событие"
    assert {providers["planner"][0]["date"], providers["planner"][1]["date"], providers["event"][0]["date"]} == {
        "2026-11-26"
    }
    assert providers["planner"][1]["key"] == "planner-run:1"
    assert providers["planner"][1]["href"] == "/tasks/1"


def _sql(condition):
    return str(condition.compile(compile_kwargs={"literal_binds": True}))


# --- filters ---------------------------------------------------------------


def test_parse_filters_keeps_order_and_refuses_unknown_or_duplicate():
    assert queries.parse_filters("today,overdue") == ("today", "overdue")
    assert queries.parse_filters(["important", "closed"]) == ("important", "closed")
    assert queries.parse_filters(None) == ()
    with pytest.raises(ValueError):
        queries.parse_filters(["today", "today"])
    with pytest.raises(ValueError):
        queries.parse_filters(["everything"])


def test_day_bounds_use_the_workspace_midnight():
    local = datetime(2026, 11, 26, 0, 30, tzinfo=timezone(timedelta(hours=3)))

    today, start, end = queries.day_bounds("Europe/Moscow", now=local)

    assert today == date(2026, 11, 26)
    assert start.astimezone(timezone.utc) == datetime(2026, 11, 25, 21, tzinfo=timezone.utc)
    assert end - start == timedelta(days=1)


def test_day_bounds_refuse_an_unknown_zone():
    with pytest.raises(ValueError, match="invalid_task_timezone"):
        queries.day_bounds("Mars/Olympus")


@pytest.mark.parametrize(
    ("name", "fragment"),
    [
        ("scheduled", "task_triggers.enabled"),
        ("overdue", "tasks.due_date <"),
        ("important", "tasks.priority IN"),
        ("commitments", "task_decisions.outcome ="),
        ("closed", "tasks.status IN"),
    ],
)
def test_each_filter_compiles_to_its_own_predicate(name, fragment):
    today, start, end = queries.day_bounds("UTC", now=datetime(2026, 11, 26, 12, tzinfo=timezone.utc))
    (condition,) = queries.predicates(
        (name,), today=today, start_utc=start, end_utc=end, now=datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
    )

    assert fragment in _sql(condition)


def test_today_covers_deadline_completion_and_pending_occurrence():
    today, start, end = queries.day_bounds("UTC", now=datetime(2026, 11, 26, 12, tzinfo=timezone.utc))
    (condition,) = queries.predicates(
        ("today",), today=today, start_utc=start, end_utc=end, now=datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
    )
    sql = _sql(condition)

    assert "tasks.due_date =" in sql
    assert "tasks.completed_at >=" in sql
    assert "task_triggers.next_due_at" in sql
    # The trigger cursor lives inside the EXISTS subquery, never in the outer FROM.
    assert "EXISTS" in sql.upper() and "task_triggers.next_due_at" in sql


def test_date_only_deadline_expires_after_its_day_but_timed_one_at_the_instant():
    today, start, end = queries.day_bounds("UTC", now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc))
    (condition,) = queries.predicates(
        ("overdue",), today=today, start_utc=start, end_utc=end, now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc)
    )
    sql = _sql(condition)

    assert "tasks.due_date < '2026-11-26'" in sql
    assert "tasks.due_at < '2026-11-26 10:00:00" in sql


def test_several_filters_are_anded():
    today, start, end = queries.day_bounds("UTC", now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc))

    conditions = queries.predicates(
        ("overdue", "important"),
        today=today,
        start_utc=start,
        end_utc=end,
        now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc),
    )

    assert len(conditions) == 2
    assert all("tasks.status IN" in _sql(item) for item in conditions)


# --- page ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "everyone"},
        {"limit": 0},
        {"limit": 101},
        {"before_id": 0},
        {"before_id": True},
    ],
)
async def test_task_page_refuses_invalid_arguments_before_reading(kwargs):
    with pytest.raises(ValueError):
        await queries.task_page(**kwargs)


@pytest.mark.asyncio
async def test_task_page_applies_filters_before_the_page_cursor(monkeypatch):
    session = FakeSession(results=[[NS(id=9), NS(id=8)], []])
    monkeypatch.setattr(queries, "async_session_maker", lambda: session)
    monkeypatch.setattr(queries.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(queries.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(
        queries.task_service, "filter_list", staticmethod(lambda query, _identity, view: (query, view)[0])
    )
    monkeypatch.setattr(
        queries.task_service,
        "project_for_actor",
        AsyncMock(side_effect=lambda rows, _session, _identity: [_task(row.id) for row in rows]),
    )
    monkeypatch.setattr(queries, "_trigger_cursors", AsyncMock(return_value={9: {"next_due_at": None, "cron": None}}))

    page = await queries.task_page(
        scope="mine",
        filters=("overdue", "important"),
        before_id=12,
        limit=1,
        timezone_name="Europe/Moscow",
        now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc),
    )

    statement = _sql(session.statements[0])
    assert "tasks.id < 12" in statement
    assert "tasks.priority IN" in statement and "tasks.due_date <" in statement
    assert statement.index("tasks.priority") < statement.index("LIMIT")
    assert page["next_before_id"] == 9
    assert [item["id"] for item in page["items"]] == [9]
    assert page["labels"] == ["Просроченные", "Важные"]
    assert page["today"] == "2026-11-26"


@pytest.mark.asyncio
async def test_task_page_annotates_overdue_and_important_from_the_local_day(monkeypatch):
    row = NS(id=3)
    session = FakeSession(results=[[row]])
    monkeypatch.setattr(queries, "async_session_maker", lambda: session)
    monkeypatch.setattr(queries.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(queries.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(
        queries.task_service, "filter_list", staticmethod(lambda query, _identity, view: (query, view)[0])
    )
    monkeypatch.setattr(
        queries.task_service,
        "project_for_actor",
        AsyncMock(return_value=[_task(3, priority="high", due_date=date(2026, 11, 25))]),
    )
    monkeypatch.setattr(queries, "_trigger_cursors", AsyncMock(return_value={}))

    page = await queries.task_page(now=datetime(2026, 11, 26, 10, tzinfo=timezone.utc), timezone_name="UTC")

    item = page["items"][0]
    assert item["overdue"] is True and item["important"] is True
    assert item["scheduled_at"] is None


@pytest.mark.asyncio
async def test_scheduled_in_range_lists_pending_occurrences_without_runs(monkeypatch):
    trigger_at = datetime(2026, 11, 26, 9, tzinfo=timezone.utc)
    session = FakeSession(results=[[(NS(id=5), trigger_at)]])
    monkeypatch.setattr(queries.task_service, "project", staticmethod(lambda row: _task(row.id)))
    page = await queries.scheduled_in_range(
        session, (4, 8, "member"), start_utc=trigger_at - timedelta(hours=1), end_utc=trigger_at + timedelta(hours=1)
    )
    assert page == [{"task_id": 5, "title": "Написать отчёт", "next_due_at": trigger_at}]
    statement = _sql(session.statements[0])
    assert "task_triggers.enabled" in statement and "task_triggers.next_due_at >=" in statement


# --- rolling window --------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"hours": 0},
        {"hours": 200},
        {"limit": 0},
        {"before_at": "2026-11-26T10:00:00"},
        {"before_at": "2026-11-26T10:00:00+00:00"},
        {"before_id": 3},
    ],
)
async def test_run_window_refuses_invalid_windows_and_cursors(kwargs):
    with pytest.raises(ValueError):
        await window.run_window(**kwargs)


@pytest.mark.asyncio
async def test_run_window_keeps_partial_and_unknown_results_visible(monkeypatch):
    now = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
    done = NS(
        id=4,
        task_id=1,
        revision=2,
        trigger_id=7,
        job_id=5,
        status="done",
        occurrence_at=now,
        recurrence_source="planner",
    )
    done.effective_at = now - timedelta(hours=2)
    done.result = {"coverage": "partial", "steps": {"collect": {"status": "done", "count": 12}}}
    failed = NS(
        id=3,
        task_id=2,
        revision=1,
        trigger_id=None,
        job_id=6,
        status="failed",
        occurrence_at=None,
        recurrence_source="message",
    )
    failed.effective_at = now - timedelta(hours=3)
    failed.result = {"coverage": "partial", "code": "read_only", "steps": {"analyze": {"status": "unavailable"}}}
    session = FakeSession(
        results=[[(done, NS(id=1, recurrence_source="planner")), (failed, NS(id=2, recurrence_source="message"))]]
    )
    monkeypatch.setattr(window, "async_session_maker", lambda: session)
    monkeypatch.setattr(window.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(window.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(window.task_service, "project", staticmethod(lambda row: _task(row.id)))
    monkeypatch.setattr(
        window,
        "_scenarios_for",
        AsyncMock(return_value={(1, 2): ["Разбор почты"]}),
    )

    page = await window.run_window(now=now)

    partial, manual = page["items"]
    assert partial["outcome"] == "partial" and partial["outcome_label"] == "Частично"
    assert partial["origin"] == "schedule" and partial["scenario"] == "Разбор почты"
    assert partial["observed"] == 12 and partial["coverage"] == "partial"
    assert manual["origin"] == "manual" and manual["origin_label"] == "Ручной запуск"
    assert manual["outcome"] == "failed" and manual["observed"] is None
    assert manual["occurrence_at"] is None
    assert page["from"] < page["to"]
    statement = _sql(session.statements[0])
    assert "task_runs.effective_at >=" in statement and "task_runs.effective_at <=" in statement


@pytest.mark.asyncio
async def test_run_window_reports_a_stable_cursor(monkeypatch):
    now = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
    rows = []
    for run_id in (9, 8, 7):
        run = NS(
            id=run_id,
            task_id=1,
            revision=1,
            trigger_id=None,
            job_id=run_id,
            status="done",
            occurrence_at=None,
            recurrence_source="planner",
        )
        run.effective_at = now - timedelta(minutes=run_id)
        run.result = None
        rows.append((run, NS(id=1, recurrence_source="planner")))
    session = FakeSession(results=[rows[:2], rows[1:]])
    monkeypatch.setattr(window, "async_session_maker", lambda: session)
    monkeypatch.setattr(window.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(window.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(window.task_service, "project", staticmethod(lambda row: _task(row.id)))
    monkeypatch.setattr(window, "_scenarios_for", AsyncMock(return_value={}))

    page = await window.run_window(limit=1, now=now)

    assert page["next_cursor"] == {"before_at": rows[0][0].effective_at.isoformat(), "before_id": 9}
    assert len(page["items"]) == 1


def test_run_window_is_routed_before_the_task_identity_path():
    from app.api.v2.tasks import router

    paths = [route.path for route in router.routes]
    assert paths.index("/tasks/run-window") < paths.index("/tasks/{task_id}")


def test_list_route_exposes_the_authorized_filters():
    import inspect

    from app.api.v2 import tasks

    signature = inspect.signature(tasks.list_tasks)
    assert "filters" in signature.parameters and "view" in signature.parameters


@pytest.mark.asyncio
async def test_http_filtered_list_serializes_annotations_and_keeps_status_and_null_view(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.v2 import tasks as api
    from app.schemas.work_tasks import WorkTaskPage

    captured = {}

    async def fake_task_page(**kwargs):
        captured.update(kwargs)
        row = _task(12, status="todo", priority="high")
        return {
            "items": [
                {
                    **row.model_dump(),
                    "overdue": True,
                    "important": True,
                    "scheduled_at": datetime(2026, 11, 26, 9, tzinfo=timezone.utc),
                    "schedule_cron": "0 9 * * *",
                }
            ],
            "scope": kwargs["scope"],
            "filters": list(kwargs["filters"]),
            "labels": ["Сегодня", "Важные"],
            "today": "2026-11-26",
            "limit": kwargs["limit"],
            "next_before_id": None,
        }

    monkeypatch.setattr(api, "task_page", fake_task_page)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides = {dep.dependency: (lambda: None) for dep in api.router.dependencies}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/tasks?filters=today&filters=important&status=todo")

    assert response.status_code == 200
    payload = response.json()
    body = WorkTaskPage.model_validate(payload)
    assert captured == {
        "scope": None,
        "filters": ("today", "important"),
        "before_id": None,
        "limit": 50,
        "status": "todo",
    }
    assert body.scope is None and body.labels == ["Сегодня", "Важные"]
    assert body.items[0].overdue is True and body.items[0].important is True
    assert payload["items"][0]["schedule_cron"] == "0 9 * * *"
    assert body.items[0].schedule_cron == "0 9 * * *"


@pytest.mark.asyncio
async def test_http_unfiltered_list_serializes_canonical_task_instances(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.api.v2 import tasks as api
    from app.schemas.work_tasks import WorkTaskPage

    monkeypatch.setattr(
        api.task_service,
        "list",
        AsyncMock(return_value={"items": [_task(21, status="todo")], "limit": 50, "next_before_id": None}),
    )
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides = {dep.dependency: (lambda: None) for dep in api.router.dependencies}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/tasks?view=mine&status=todo")

    assert response.status_code == 200
    body = WorkTaskPage.model_validate(response.json())
    assert [item.id for item in body.items] == [21]
    assert body.items[0].schedule_cron is None


@pytest.mark.asyncio
async def test_http_run_window_and_tool_return_canonical_href_and_bounded_scenario(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.agent.toolset import work_tasks as tool
    from app.api.v2 import tasks as api
    from app.core.pii import PIIError

    monkeypatch.setattr(window, "decrypt_pii", lambda _val: (_ for _ in ()).throw(PIIError("bad key")))
    assert window._scenario_names("cipher") == []
    monkeypatch.setattr(window, "decrypt_pii", lambda _val: '{"plan": {"steps": "bad"}, "methodology": null}')
    assert window._scenario_names("cipher") == []
    bounded = window._bound_scenario(["А" * 600])
    assert bounded is not None and len(bounded) == 500

    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    run = NS(
        id=11,
        task_id=42,
        revision=1,
        trigger_id=None,
        job_id=None,
        status="done",
        occurrence_at=None,
        recurrence_source="planner",
    )
    run.effective_at = now - timedelta(hours=1)
    run.result = None
    session = FakeSession(results=[[(run, NS(id=42, recurrence_source="planner"))]])
    monkeypatch.setattr(window, "async_session_maker", lambda: session)
    monkeypatch.setattr(window.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(window.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(window.task_service, "project", staticmethod(lambda row: _task(row.id)))
    monkeypatch.setattr(window, "_scenarios_for", AsyncMock(return_value={(42, 1): ["А" * 600]}))

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides = {dep.dependency: (lambda: None) for dep in api.router.dependencies}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/tasks/run-window?hours=24")

    assert response.status_code == 200
    payload = response.json()
    assert payload["items"][0]["href"] == "/tasks/42"
    assert len(payload["items"][0]["scenario"]) == 500

    monkeypatch.setattr(window, "run_window", AsyncMock(return_value=payload))
    tool_result = await tool.work_task_run_window(hours=24)
    assert tool_result["items"][0]["href"] == "/tasks/42"


@pytest.mark.asyncio
async def test_calendar_exposes_denied_pending_branch_and_skips_page2_and_calendar_source(monkeypatch):
    from datetime import date

    from app.services.workspace import task_surface as surface

    monkeypatch.setattr(surface, "has_permission", lambda *_a: True)
    monkeypatch.setattr(surface, "get_current_user", lambda: object())
    monkeypatch.setattr(surface, "async_session_maker", FakeSession)
    monkeypatch.setattr(surface, "actor_identity", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(
        surface,
        "planner_service",
        NS(
            calendar_range=AsyncMock(
                return_value={
                    "items": [
                        NS(
                            id=1,
                            title="Срок",
                            status="todo",
                            recurrence_source="planner",
                            due_date=date(2026, 11, 26),
                            due_at=None,
                        )
                    ],
                    "next_before_id": None,
                }
            )
        ),
    )
    monkeypatch.setattr(
        surface,
        "calendar_service",
        NS(events_range=AsyncMock(return_value={"state": "available", "complete": True, "items": []})),
    )
    monkeypatch.setattr(surface, "_agent_page", AsyncMock(return_value=([], True)))

    denied_pending = AsyncMock(side_effect=PermissionError("denied"))
    monkeypatch.setattr("app.services.workspace.task_queries.scheduled_in_range", denied_pending)

    page1 = await surface.calendar_view(timezone_name="UTC", year=2026, month=11)
    planner = next(p for p in page1["providers"] if p["kind"] == "planner")
    assert planner["status"] == "available"
    assert planner["pending_status"] == "denied"
    assert planner["range_complete"] is False

    page2 = await surface.calendar_view(timezone_name="UTC", year=2026, month=11, before_planner=10)
    planner2 = next(p for p in page2["providers"] if p["kind"] == "planner")
    assert [item["key"] for item in planner2["items"]] == ["planner:1"]
    assert denied_pending.await_count == 1

    many_pending = [
        {
            "task_id": idx,
            "title": f"Запуск {idx}",
            "next_due_at": datetime(2026, 11, 26, 9, tzinfo=timezone.utc),
        }
        for idx in range(1, 52)
    ]
    monkeypatch.setattr("app.services.workspace.task_queries.scheduled_in_range", AsyncMock(return_value=many_pending))
    truncated = await surface.calendar_view(timezone_name="UTC", year=2026, month=11)
    planner_trunc = next(p for p in truncated["providers"] if p["kind"] == "planner")
    assert planner_trunc["pending_truncated"] is True
    assert planner_trunc["range_complete"] is False
    assert sum(1 for item in planner_trunc["items"] if item["key"].startswith("planner-run:")) == 50


@pytest.mark.asyncio
async def test_scheduled_in_range_excludes_calendar_source():
    session = FakeSession(results=[[]])
    await queries.scheduled_in_range(
        session,
        (4, 8, "member"),
        start_utc=datetime(2026, 11, 1, tzinfo=timezone.utc),
        end_utc=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    assert "tasks.recurrence_source != 'calendar'" in _sql(session.statements[0])


@pytest.mark.asyncio
async def test_trigger_cursors_scope_by_tenant():
    session = FakeSession(results=[[]])
    await queries._trigger_cursors(session, 9, [1, 2])
    assert "task_triggers.tenant_id = 9" in _sql(session.statements[0])
