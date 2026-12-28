"""P22-T08: unified task list, creation entry and card projection (no DB)."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.services.planner.canonical_tasks import CanonicalTaskOut
from app.services.workspace import task_hub as hub
from app.services.workspace import task_surface as surface

__source_only__ = True


class AsyncContext:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class Rows(list):
    def first(self):
        return self[0] if self else None

    def all(self):
        return list(self)


class FakeSession(AsyncContext):
    def __init__(self):
        self.results = []

    def begin(self):
        return AsyncContext()

    async def scalars(self, _query):
        return Rows(self.results.pop(0) if self.results else [])

    async def scalar(self, _query):
        return self.results.pop(0) if self.results else None

    async def execute(self, _query):
        return Rows(self.results.pop(0) if self.results else [])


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
        "visibility": "private",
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
    }
    values.update(changes)
    return CanonicalTaskOut(**values)


def _patch_list_dependencies(monkeypatch, session, rows):
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(hub.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(hub.task_service, "filter_list", staticmethod(lambda query, _identity, view: (query, view)[0]))
    session.results = [rows]
    monkeypatch.setattr(hub.task_service, "project_for_actor", AsyncMock(return_value=[_task(row.id) for row in rows]))
    monkeypatch.setattr(
        hub,
        "_latest_runs",
        AsyncMock(return_value={1: {"run_id": 5, "status": "done", "status_label": "результат готов"}}),
    )
    monkeypatch.setattr(hub, "_task_triggers", AsyncMock(return_value={1: {"next_run_at": "2026-11-10T09:00+00:00"}}))
    monkeypatch.setattr(
        hub,
        "_task_scenarios",
        AsyncMock(return_value={1: {"has_scenario": True, "scenario_name": "Brand Pulse", "run_revision": 1}}),
    )
    monkeypatch.setattr(hub, "_delegable", AsyncMock(return_value={1}))
    monkeypatch.setattr(hub.task_service, "_can_edit", AsyncMock(return_value=False))
    monkeypatch.setattr(hub.task_service, "can_run", AsyncMock(side_effect=lambda session, row, identity: row.id == 1))
    monkeypatch.setattr(hub, "has_permission", lambda *_a: True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "everyone"},
        {"before_id": 0},
        {"before_id": True},
    ],
)
async def test_task_list_refuses_invalid_query_before_reading(kwargs):
    with pytest.raises(ValueError, match="invalid_task_query"):
        await hub.task_list(**kwargs)


@pytest.mark.asyncio
async def test_task_list_projects_labels_links_and_annotations(monkeypatch):
    session = FakeSession()
    rows = [NS(id=1), NS(id=2)]
    _patch_list_dependencies(monkeypatch, session, rows)

    page = await hub.task_list(scope="mine")

    first = page["items"][0]
    assert first["href"] == "/web/tasks/1"
    assert first["status_label"] == "Ожидает" and first["visibility_label"] == "Личная"
    assert first["latest_run"]["status_label"] == "результат готов"
    assert first["next_run_at"] == "2026-11-10T09:00+00:00"
    assert first["delegable"] is True
    assert first["can_run"] is True
    assert page["items"][1]["can_run"] is False
    assert page["scope"] == "mine" and page["can_manage"] is True


@pytest.mark.asyncio
async def test_task_list_marks_the_active_run_for_its_row(monkeypatch):
    session = FakeSession()
    _patch_list_dependencies(monkeypatch, session, [NS(id=1)])
    monkeypatch.setattr(
        hub, "_active_runs", AsyncMock(return_value={1: {"id": 9, "status": "running", "status_label": "выполняется"}})
    )

    page = await hub.task_list()

    assert page["items"][0]["active_run"]["id"] == 9


@pytest.mark.asyncio
async def test_task_list_reports_the_next_page_cursor(monkeypatch):
    session = FakeSession()
    rows = [NS(id=row_id) for row_id in range(5, 0, -1)]
    _patch_list_dependencies(monkeypatch, session, rows)
    monkeypatch.setattr(hub, "PAGE_SIZE", 4)
    monkeypatch.setattr(
        hub.task_service, "project_for_actor", AsyncMock(return_value=[_task(row.id) for row in rows[:4]])
    )

    page = await hub.task_list()

    assert page["next_before_id"] == 2
    assert [item["id"] for item in page["items"]] == [5, 4, 3, 2]


@pytest.mark.asyncio
async def test_create_task_validates_the_origin_before_the_canonical_write(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    origin = AsyncMock(side_effect=PermissionError("denied"))
    monkeypatch.setattr("app.services.workspace.task_surface.quick_origin", origin)
    create = AsyncMock()
    monkeypatch.setattr(hub.task_service, "create", create)

    with pytest.raises(PermissionError):
        await hub.create_task(title="Позвонить", origin="document", origin_id=6)

    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_task_persists_a_title_only_task_without_a_run(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr("app.services.workspace.task_surface.quick_origin", AsyncMock(return_value=None))
    create = AsyncMock(return_value=NS(id=11))
    monkeypatch.setattr(hub.task_service, "create", create)

    task = await hub.create_task(title="Позвонить поставщику")

    assert task.id == 11
    request = create.await_args.args[0]
    assert request.title == "Позвонить поставщику" and request.visibility == "private"
    assert request.due_at is None and request.due_date is None
    assert create.await_args.kwargs["session"] is session


@pytest.mark.asyncio
async def test_create_task_keeps_the_deadline_and_assignee_from_the_editor(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr("app.services.workspace.task_surface.quick_origin", AsyncMock(return_value=None))
    create = AsyncMock(return_value=NS(id=12))
    monkeypatch.setattr(hub.task_service, "create", create)
    from datetime import date

    await hub.create_task(
        title="Проверить договор",
        due_date=date(2026, 11, 13),
        assignee_id=9,
        visibility="shared",
    )

    request = create.await_args.args[0]
    assert request.due_date == date(2026, 11, 13) and request.due_at is None
    assert request.assignee_id == 9 and request.visibility == "shared"


@pytest.mark.asyncio
async def test_card_combines_summary_authorized_actions_and_receipts(monkeypatch):
    session = FakeSession()
    trigger = NS(
        enabled=True, cron_expression="0 9 * * *", timezone_name="UTC", next_due_at="2026-11-10T09:00+00:00", revision=2
    )
    session.results = [trigger, [(9, "anna", "collaborator", False, True)]]
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(
        hub.task_service,
        "_task",
        AsyncMock(
            return_value=NS(id=1, tenant_id=4, owner_user_id=8, recurrence_source="planner", visibility="shared")
        ),
    )
    monkeypatch.setattr(
        hub.task_service, "project_for_actor", AsyncMock(return_value=[_task(1, due_date="2026-11-13")])
    )
    actions = {"version": 3, "actions": [{"reference": "edit"}], "pending_decisions": []}
    monkeypatch.setattr("app.services.workspace.task_surface.canonical_task_actions", AsyncMock(return_value=actions))
    monkeypatch.setattr(hub, "run_history", AsyncMock(return_value=[{"run_id": 4, "status": "done", "revision": 2}]))

    card = await hub.card(1)

    assert card["task"]["status_label"] == "Ожидает"
    assert card["task"]["can_share"] is True
    assert "extended_href" not in card["task"]
    assert card["task"]["trigger"]["cron"] == "0 9 * * *"
    assert card["task"]["participants"] == [
        {"user_id": 9, "username": "anna", "role": "collaborator", "can_run": False, "can_edit_queries": True}
    ]
    assert card["actions"] is actions
    assert card["receipts"][0]["run_id"] == 4


@pytest.mark.asyncio
async def test_calendar_marks_deadline_run_and_event_items(monkeypatch):
    from datetime import date, datetime, timezone

    monkeypatch.setattr(surface, "has_permission", lambda *_a: True)
    monkeypatch.setattr(surface, "get_current_user", lambda: object())
    mapping_queries = []

    class CalendarSession(FakeSession):
        def begin_nested(self):
            return AsyncContext()

        async def execute(self, query):
            params = query.compile().params
            namespace = params["legacy_namespace_1"]
            mapping_queries.append((namespace, params["legacy_id_1"], params["tenant_id_1"]))
            return Rows([(1, 42)])

    monkeypatch.setattr(surface, "async_session_maker", CalendarSession)
    monkeypatch.setattr(surface.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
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
                            due_date=date(2026, 11, 1),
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
                    "items": [{"title": "Встреча", "when": "2026-11-02T10:00+00:00"}],
                }
            )
        ),
    )
    monkeypatch.setattr(surface, "actor_identity", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr("app.services.workspace.task_queries.canonical_deadlines_in_range", AsyncMock(return_value=[]))
    pending = {"task_id": 108, "title": "Сбор", "next_due_at": datetime(2026, 11, 3, 10, tzinfo=timezone.utc)}
    monkeypatch.setattr("app.services.workspace.task_queries.scheduled_in_range", AsyncMock(return_value=[pending]))

    result = await surface.calendar_view(timezone_name="UTC", year=2026, month=11)

    kinds = {provider["kind"]: provider["items"][0] for provider in result["providers"]}
    assert kinds["planner"]["kind_label"] == "Срок"
    assert kinds["event"]["kind_label"] == "Событие"
    run = result["providers"][0]["items"][1]
    assert run["kind_label"] == "Запуск"
    assert kinds["planner"]["href"] == "/tasks/42"
    assert run["href"] == "/tasks/108"
    assert mapping_queries == [("planner", [1], 4)]


@pytest_asyncio.fixture
async def hub_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from httpx import ASGITransport, AsyncClient
    from starlette.middleware.sessions import SessionMiddleware

    from app.web import task_surface as routes

    grants = {("plannertask", hub.ActionType.VIEW), ("plannertask", hub.ActionType.CREATE)}
    monkeypatch.setattr(routes, "get_current_user", lambda: NS(id=8))
    monkeypatch.setattr(routes, "has_permission", lambda _user, resource, action: (resource, action) in grants)
    monkeypatch.setattr(
        routes,
        "render",
        lambda _request, _template, status_code=200, **context: HTMLResponse(
            str(context.get("form_values", {}).get("title", "")), status_code=status_code
        ),
    )
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")
    app.include_router(routes.router)
    app.state.csrf_manager = NS(verify_token=lambda token: token == "valid")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield NS(client=client, routes=routes, grants=grants)


@pytest.mark.asyncio
async def test_hub_refuses_a_viewer_without_any_task_permission(hub_client):
    hub_client.grants.discard(("plannertask", hub.ActionType.VIEW))

    response = await hub_client.client.get("/tasks")

    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "/web"])
async def test_removed_external_task_source_page_is_a_plain_404(prefix):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.web import web_router

    app = FastAPI()
    app.include_router(web_router, prefix=prefix)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"{prefix}/tasks/sources")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_stale_source_filter_renders_the_plain_list(hub_client, monkeypatch):
    listed = AsyncMock(
        return_value={
            "items": [],
            "scope": "mine",
            "next_before_id": None,
            "can_team": True,
            "can_manage": True,
        }
    )
    monkeypatch.setattr(hub, "task_list", listed)
    monkeypatch.setattr(hub, "pending_decisions", AsyncMock(return_value={"items": [], "total": 0}))

    response = await hub_client.client.get("/tasks?source=services&source_cursor=page-2")

    assert response.status_code == 200
    listed.assert_awaited_once_with(scope="mine", before_id=None, status="open", priority=None)


@pytest.mark.asyncio
async def test_hub_creation_requires_csrf_before_any_write(hub_client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)

    response = await hub_client.client.post("/tasks/new", data={"_csrf": "bad", "title": "Call"})

    assert response.status_code == 403
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_hub_cancel_returns_to_the_origin_without_creating(hub_client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)
    origin = AsyncMock(return_value={"kind": "message", "id": 8, "href": "/communications?thread_id=3"})

    monkeypatch.setattr("app.services.workspace.task_surface.quick_origin", origin)
    response = await hub_client.client.post(
        "/tasks/new",
        data={
            "_csrf": "valid",
            "title": "Call",
            "origin": "message",
            "origin_id": "8",
            "thread_id": "3",
            "cancel": "1",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/communications?thread_id=3"
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_hub_time_without_a_date_is_rejected(hub_client, monkeypatch):
    monkeypatch.setattr(hub, "members", AsyncMock(return_value=[]))
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)

    response = await hub_client.client.post("/tasks/new", data={"_csrf": "valid", "title": "Call", "due_time": "09:00"})

    assert response.status_code == 422 and response.text == "Call"
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_deadline_route_rejects_a_time_without_a_date_before_the_write(hub_client, monkeypatch):
    monkeypatch.setattr(hub.task_service, "get", AsyncMock(return_value=_task(7)))
    monkeypatch.setattr(hub, "card", AsyncMock(return_value={"task": {"can_share": False}, "actions": {"actions": []}}))
    reschedule = AsyncMock()
    monkeypatch.setattr(hub, "reschedule", reschedule)

    response = await hub_client.client.post(
        "/tasks/7/deadline", data={"_csrf": "valid", "expected_version": "3", "due_time": "09:00"}
    )

    assert response.status_code == 422
    reschedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_detail_route_maps_an_invisible_task_to_404(hub_client, monkeypatch):
    monkeypatch.setattr(hub, "card", AsyncMock(side_effect=surface.PlannerUnavailable("missing")))

    response = await hub_client.client.get("/tasks/77")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_run_route_requires_the_intent_shown_on_the_card(hub_client, monkeypatch):
    admit = AsyncMock(return_value=NS(run_id=17))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)
    data = {"_csrf": "valid", "request_key": "one-click", "expected_revision": "2"}
    for _ in range(2):
        response = await hub_client.client.post("/tasks/7/run", data=data)
        assert response.status_code == 303
    assert admit.await_count == 2
    for call in admit.await_args_list:
        assert call.args == (7,)
        assert call.kwargs == {"expected_revision": 2, "request_key": "one-click", "replace_run_id": None}
    missing = await hub_client.client.post("/tasks/7/run", data={"_csrf": "valid"})
    assert missing.status_code == 422
    assert admit.await_count == 2


@pytest.mark.asyncio
async def test_run_route_refuses_a_task_without_a_published_plan(hub_client, monkeypatch):
    from app.services.execution_plan_contracts import ExecutionPlanError

    admit = AsyncMock(side_effect=ExecutionPlanError("plan_unavailable"))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)
    response = await hub_client.client.post(
        "/tasks/7/run", data={"_csrf": "valid", "expected_revision": 1, "request_key": "one-click"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/web/tasks/7"
    admit.assert_awaited_once_with(7, expected_revision=1, request_key="one-click", replace_run_id=None)


@pytest.mark.asyncio
async def test_run_route_returns_a_modal_receipt_for_json(hub_client, monkeypatch):
    admit = AsyncMock(return_value=NS(run_id=17, job_id=3, status="pending", replayed=False))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)

    response = await hub_client.client.post(
        "/tasks/7/run",
        data={"_csrf": "valid", "expected_revision": 2, "request_key": "one-click"},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["run_id"] == 17 and data["job_id"] == 3
    assert data["status_url"] == "/web/tasks/7/runs/17/status"
    assert data["task_url"] == "/web/tasks/7"


@pytest.mark.asyncio
async def test_run_route_explains_a_refused_admission_for_json(hub_client, monkeypatch):
    from app.services.execution_plan_contracts import ExecutionPlanError

    admit = AsyncMock(side_effect=ExecutionPlanError("reauth_required", auth_provider="vk"))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)

    response = await hub_client.client.post(
        "/tasks/7/run",
        data={"_csrf": "valid", "expected_revision": 2, "request_key": "one-click"},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 409
    data = response.json()
    assert data["ok"] is False and data["code"] == "reauth_required"
    assert "подключить доступ" in data["title"]
    assert data["task_url"] == "/web/tasks/7"
    assert data["auth_url"] == "/connections/vk/authorize"
    assert data["auth_provider"] == "vk"
    for provider, target in [
        (None, "/web/settings?tab=connections"),
        ("yandex_mail", "/web/settings?tab=connections#conn-ws-email"),
    ]:
        admit.side_effect = ExecutionPlanError("reauth_required", auth_provider=provider)
        response = await hub_client.client.post(
            "/tasks/7/run",
            data={"_csrf": "valid", "expected_revision": 2, "request_key": "retry"},
            headers={"Accept": "application/json"},
        )
        assert response.status_code == 409 and response.json()["auth_url"] == target


@pytest.mark.asyncio
async def test_run_route_returns_structured_invalid_form_error_for_json(hub_client, monkeypatch):
    admit = AsyncMock()
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)

    response = await hub_client.client.post(
        "/tasks/7/run",
        data={"_csrf": "expired", "expected_revision": 2, "request_key": "one-click"},
        headers={"Accept": "application/json"},
    )

    assert response.status_code == 403
    data = response.json()
    assert data["ok"] is False
    assert data["code"] == "invalid_form"
    assert data["title"] == "Сессия формы устарела"
    assert data["message"] == "Не удалось подтвердить форму запуска."
    assert data["hint"] == "Обновите страницу и повторите запуск."
    assert data["task_url"] == "/web/tasks/7"
    admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_status_route_returns_the_live_fragment(hub_client, monkeypatch):
    view = {
        "task_id": 7,
        "task_title": "Собрать сводку",
        "task_url": "/web/tasks/7",
        "run_id": 5,
        "status": "running",
        "terminal": False,
        "receipt": {
            "run_id": 5,
            "status": "running",
            "status_label": "Выполняется",
            "effective_at": None,
            "scheduled": False,
            "waiting_reason": "",
            "phases": [
                {
                    "key": "collection",
                    "label": "Сбор данных",
                    "percent": 40,
                    "processed": 4,
                    "total": 10,
                    "state": "running",
                    "note": "Выполняется",
                }
            ],
            "live": True,
        },
        "outcome": {"tone": "live", "title": "Выполняется", "message": "", "hint": "", "counts": []},
    }
    monkeypatch.setattr("app.services.workspace.task_hub.run_status", AsyncMock(return_value=view))

    response = await hub_client.client.get("/tasks/7/runs/5/status")

    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True and data["terminal"] is False
    assert "Сбор данных" in data["html"] and "40%" in data["html"]

    assert "auth_provider" not in data and "auth_url" not in data
    from types import SimpleNamespace

    from app.services.task_run_outcomes import run_outcome

    view.update(
        status="failed",
        terminal=True,
        outcome=run_outcome(
            SimpleNamespace(
                status="failed", result={"code": "reauthorization_required", "auth_provider": "yandex_disk"}
            )
        ),
    )
    view["receipt"].update(status="failed", status_label="Ошибка", live=False)
    status = (await hub_client.client.get("/tasks/7/runs/5/status")).json()
    assert status["auth_provider"] == "yandex_disk"
    assert status["auth_url"] == "/web/settings?tab=connections#conn-ws-yandex_disk"
    assert status["auth_url"] in status["html"] and status["auth_label"] in status["html"]
    assert "/connections/vk/authorize" not in status["html"]


@pytest.mark.asyncio
async def test_delete_confirmation_requires_explicit_consent(hub_client, monkeypatch):
    confirm = AsyncMock()
    monkeypatch.setattr("app.services.commands.task_deletion.task_deletion_service.confirm", confirm)

    response = await hub_client.client.post(
        "/tasks/7/delete", data={"_csrf": "valid", "confirmation": "token", "scope": "occurrence"}
    )

    assert response.status_code == 422
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_decision_preview_routes_to_the_decision_service(hub_client, monkeypatch):
    preview = AsyncMock(return_value={"label": "Принять", "confirmation": "token", "source": "planner", "reason": None})
    monkeypatch.setattr("app.services.commands.task_decisions.task_decision_service.preview", preview)

    response = await hub_client.client.post(
        "/tasks/7/decisions/preview",
        data={"_csrf": "valid", "reference": "approve_plan", "outcome": "accepted"},
    )

    assert response.status_code == 200
    assert preview.await_args.args[:2] == (7, "approve_plan")


@pytest.mark.asyncio
async def test_closure_confirm_routes_to_the_closure_service(hub_client, monkeypatch):
    confirm = AsyncMock(return_value={"status": "done"})
    monkeypatch.setattr("app.services.commands.task_closure.task_closure_service.confirm", confirm)

    response = await hub_client.client.post(
        "/tasks/7/close",
        data={"_csrf": "valid", "confirmation": "token", "confirm": "yes"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/web/tasks/7"
    confirm.assert_awaited_once()


@pytest.mark.asyncio
async def test_schedule_preview_and_confirmation_go_through_the_trigger_service(hub_client, monkeypatch):
    task = _task(7, version=4)
    monkeypatch.setattr(
        hub,
        "card",
        AsyncMock(return_value={"task": {**task.model_dump(), "trigger": {"cron": "0 9 * * *", "timezone": "UTC"}}}),
    )
    configure = AsyncMock(return_value={"enabled": True})
    monkeypatch.setattr("app.services.task_run_triggers.task_trigger_service.configure", configure)

    preview = await hub_client.client.post(
        "/tasks/7/schedule/preview", data={"_csrf": "valid", "revision": "2", "enabled": "yes"}
    )
    assert preview.status_code == 200
    configure.assert_not_awaited()

    confirmed = await hub_client.client.post(
        "/tasks/7/schedule",
        data={
            "_csrf": "valid",
            "revision": "2",
            "enabled": "yes",
            "expected_version": "4",
            "confirm": "yes",
        },
        follow_redirects=False,
    )
    assert confirmed.status_code == 303
    configure.assert_awaited_once_with(7, revision=2, expected_version=4, enabled=True)


def _templates():
    from pathlib import Path
    from urllib.parse import quote

    from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined

    root = Path(__file__).resolve().parents[2] / "app/web/templates"
    env = Environment(
        loader=ChoiceLoader(
            [
                DictLoader(
                    {"web/base.html": "{% block page_actions %}{% endblock %}{% block content %}{% endblock %}"}
                ),
                FileSystemLoader(root),
            ]
        ),
        undefined=StrictUndefined,
        autoescape=True,
    )
    env.filters["urlencode"] = lambda value: quote(str(value), safe="")
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    return env


def _tab_context():
    return {
        "tabs": (("hub", "Задачи", "/tasks"), ("calendar", "Календарь", "/tasks/calendar")),
        "active_tab": "hub",
        "perms": NS(can=lambda _resource, _action: True),
        "csrf": "token",
        "digest_link": None,
    }


def test_hub_template_exposes_scope_views_labels_and_decisions():
    env = _templates()
    context = _tab_context()
    context.update(
        page={
            "items": [],
            "scope": "mine",
            "next_before_id": None,
            "can_team": True,
            "can_manage": True,
        },
        decisions={"items": [], "total": 0},
        can_create=True,
        can_delegate=False,
    )

    html = env.get_template("web/task_hub.html").render(**context)

    assert "Ждут моего решения" in html
    assert "scope=team" in html and "Календарь" in html
    assert "Из сервисов" not in html and "Подключения" not in html
    assert "/tasks/new" in html
    assert "data-task-run-modal" in html and "data-task-run-toasts" in html


def test_detail_template_shows_steps_labels_and_confirmed_actions():
    env = _templates()
    context = _tab_context()
    context.update(
        task={
            **_task(1).model_dump(),
            "status_label": "К выполнению",
            "visibility_label": "Личная",
            "href": "/tasks/1",
            "extended_href": None,
            "trigger": None,
            "participants": [],
        },
        actions={
            "version": 3,
            "actions": [{"reference": "edit"}, {"reference": "delete"}, {"reference": "run"}],
            "pending_decisions": [],
        },
        receipts=[],
        can_manage=True,
        due_input="2026-11-13",
    )

    html = env.get_template("web/task_hub_detail.html").render(**context)

    assert "Срок" in html and "Запуск" in html
    assert "/tasks/1/delete/preview" in html
    assert "/tasks/1/run" in html
    assert "Ждут моего решения" in html


def test_detail_template_hides_mutations_without_an_authorized_action():
    env = _templates()
    context = _tab_context()
    context.update(
        task={
            **_task(1).model_dump(),
            "status_label": "Готово",
            "visibility_label": "Личная",
            "href": "/tasks/1",
            "extended_href": None,
            "trigger": None,
            "participants": [],
            "due_input": "2026-11-13",
            "due_time_input": "09:00",
        },
        actions={"version": 4, "actions": [{"reference": "reopen"}], "pending_decisions": []},
        receipts=[],
        can_manage=True,
    )

    html = env.get_template("web/task_hub_detail.html").render(**context)

    assert "Вернуть в работу" in html
    assert "/tasks/1/delete/preview" not in html
    assert 'action="/web/tasks/1/run"' not in html


def test_confirm_template_carries_the_previewed_scope_and_token():
    env = _templates()
    context = _tab_context()
    context.update(
        task_id=1,
        kind="delete",
        heading="Удалить задачу?",
        description="Задача будет скрыта.",
        lines={"Задач в серии": 1},
        action="/tasks/1/delete",
        confirmation="token",
        submit="Удалить задачу",
        delete_scope="occurrence",
    )

    html = env.get_template("web/task_hub_confirm.html").render(**context)

    assert 'name="scope" value="occurrence"' in html
    assert 'name="confirmation" value="token"' in html
    assert "Подтверждение действует ограниченное время" in html


def test_run_modal_hides_duplicate_close_and_open_link_when_embedded():
    from bs4 import BeautifulSoup

    env = _templates()
    standalone = BeautifulSoup(
        env.get_template("web/_task_run_modal.html").render(embedded_editor=False), "html.parser"
    )
    assert standalone.select_one(".task-run-modal-back").has_attr("hidden")
    assert not standalone.select_one(".task-run-modal-close").has_attr("hidden")
    assert standalone.select_one("[data-task-run-stop]") is not None
    assert "Остановить работу" in standalone.select_one("[data-task-run-stop]").get_text()
    assert standalone.select_one("[data-task-run-task-link]").has_attr("hidden")

    embedded = BeautifulSoup(env.get_template("web/_task_run_modal.html").render(embedded_editor=True), "html.parser")
    assert not embedded.select_one(".task-run-modal-back").has_attr("hidden")
    assert "← К задаче" in embedded.select_one(".task-run-modal-back").get_text()
    assert embedded.select_one(".task-run-modal-close").has_attr("hidden")
    assert embedded.select_one("[data-task-run-task-link]").has_attr("hidden")
