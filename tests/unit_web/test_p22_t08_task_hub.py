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
    monkeypatch.setattr(hub, "_next_runs", AsyncMock(return_value={1: "2026-11-10T09:00+00:00"}))
    monkeypatch.setattr(hub, "_delegable", AsyncMock(return_value={1}))
    monkeypatch.setattr(hub, "has_permission", lambda *_a: True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "everyone"},
        {"source": "provider"},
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

    page = await hub.task_list(scope="mine", source="local")

    first = page["items"][0]
    assert first["href"] == "/app/task-hub/items/1"
    assert first["status_label"] == "К выполнению" and first["visibility_label"] == "Личная"
    assert first["latest_run"]["status_label"] == "результат готов"
    assert first["next_run_at"] == "2026-11-10T09:00+00:00"
    assert first["delegable"] is True
    assert page["scope"] == "mine" and page["can_manage"] is True
    assert page["show_local"] is True and page["show_services"] is False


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
    session.results = [trigger, [(9, "anna", "collaborator")]]
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(hub.task_service, "_task", AsyncMock(return_value=NS(id=1, tenant_id=4, owner_user_id=8)))
    monkeypatch.setattr(
        hub.task_service, "project_for_actor", AsyncMock(return_value=[_task(1, due_date="2026-11-13")])
    )
    actions = {"version": 3, "actions": [{"reference": "edit"}], "pending_decisions": []}
    monkeypatch.setattr("app.services.workspace.task_surface.canonical_task_actions", AsyncMock(return_value=actions))
    monkeypatch.setattr(
        "app.services.task_run_admission.task_run_service.list_receipts",
        AsyncMock(return_value={"items": [{"run_id": 4, "status": "done", "revision": 2}]}),
    )

    card = await hub.card(1)

    assert card["task"]["status_label"] == "К выполнению"
    assert card["task"]["can_share"] is True
    assert "extended_href" not in card["task"]
    assert card["task"]["trigger"]["cron"] == "0 9 * * *"
    assert card["task"]["participants"] == [{"user_id": 9, "username": "anna", "role": "collaborator"}]
    assert card["actions"] is actions
    assert card["receipts"][0]["run_id"] == 4


def test_agent_card_link_preserves_the_legacy_surface_without_a_visible_mapping():
    assert surface._agent_card_href(5, {}) == "/app/tasks/5"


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
            # Even when legacy planner and agent IDs coincide, the identities
            # live in separate namespaces and can refer to different tasks.
            return Rows([(1, 42 if namespace == "planner" else 108)])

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
    agent = NS(
        id=1,
        name="Сбор",
        job_type="collect",
        next_run_at=datetime(2026, 11, 3, 10, tzinfo=timezone.utc),
        payload={"planner_reference": {"tenant_id": 4, "task_id": 1}},
    )
    monkeypatch.setattr(surface, "_agent_page", AsyncMock(return_value=([agent], True)))

    result = await surface.calendar_view(timezone_name="UTC", year=2026, month=11)

    kinds = {provider["kind"]: provider["items"][0] for provider in result["providers"]}
    assert kinds["planner"]["kind_label"] == "Срок"
    assert kinds["event"]["kind_label"] == "Событие"
    assert kinds["agent"]["kind_label"] == "Запуск"
    assert kinds["planner"]["href"] == "/app/task-hub/items/42"
    assert kinds["agent"]["href"] == "/app/task-hub/items/108"
    assert mapping_queries == [("planner", [1], 4), ("agent", [1], 4)]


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

    response = await hub_client.client.get("/task-hub")

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_hub_creation_requires_csrf_before_any_write(hub_client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)

    response = await hub_client.client.post("/task-hub/new", data={"_csrf": "bad", "title": "Call"})

    assert response.status_code == 403
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_hub_cancel_returns_to_the_origin_without_creating(hub_client, monkeypatch):
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)
    origin = AsyncMock(return_value={"kind": "message", "id": 8, "href": "/app/communications?thread_id=3"})

    monkeypatch.setattr("app.services.workspace.task_surface.quick_origin", origin)
    response = await hub_client.client.post(
        "/task-hub/new",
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
    assert response.headers["location"] == "/app/communications?thread_id=3"
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_hub_time_without_a_date_is_rejected(hub_client, monkeypatch):
    monkeypatch.setattr(hub, "members", AsyncMock(return_value=[]))
    create = AsyncMock()
    monkeypatch.setattr(hub, "create_task", create)

    response = await hub_client.client.post(
        "/task-hub/new", data={"_csrf": "valid", "title": "Call", "due_time": "09:00"}
    )

    assert response.status_code == 422 and response.text == "Call"
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_deadline_route_rejects_a_time_without_a_date_before_the_write(hub_client, monkeypatch):
    monkeypatch.setattr(hub.task_service, "get", AsyncMock(return_value=_task(7)))
    monkeypatch.setattr(hub, "card", AsyncMock(return_value={"task": {"can_share": False}, "actions": {"actions": []}}))
    reschedule = AsyncMock()
    monkeypatch.setattr(hub, "reschedule", reschedule)

    response = await hub_client.client.post(
        "/task-hub/items/7/deadline", data={"_csrf": "valid", "expected_version": "3", "due_time": "09:00"}
    )

    assert response.status_code == 422
    reschedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_detail_route_maps_an_invisible_task_to_404(hub_client, monkeypatch):
    monkeypatch.setattr(hub, "card", AsyncMock(side_effect=surface.PlannerUnavailable("missing")))

    response = await hub_client.client.get("/task-hub/items/77")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_run_route_requires_the_intent_shown_on_the_card(hub_client, monkeypatch):
    admit = AsyncMock(return_value=NS(run_id=17))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)
    data = {"_csrf": "valid", "request_key": "one-click", "expected_revision": "2"}
    for _ in range(2):
        response = await hub_client.client.post("/task-hub/items/7/run", data=data)
        assert response.status_code == 303
    assert admit.await_count == 2
    for call in admit.await_args_list:
        assert call.args == (7,)
        assert call.kwargs == {"expected_revision": 2, "request_key": "one-click"}
    missing = await hub_client.client.post("/task-hub/items/7/run", data={"_csrf": "valid"})
    assert missing.status_code == 422
    assert admit.await_count == 2


@pytest.mark.asyncio
async def test_run_route_refuses_a_task_without_a_published_plan(hub_client, monkeypatch):
    from app.services.execution_plan_contracts import ExecutionPlanError

    admit = AsyncMock(side_effect=ExecutionPlanError("plan_unavailable"))
    monkeypatch.setattr("app.services.task_run_admission.task_run_service.admit_manual", admit)
    response = await hub_client.client.post(
        "/task-hub/items/7/run", data={"_csrf": "valid", "expected_revision": 1, "request_key": "one-click"}
    )
    assert response.status_code == 409
    admit.assert_awaited_once_with(7, expected_revision=1, request_key="one-click")


@pytest.mark.asyncio
async def test_delete_confirmation_requires_explicit_consent(hub_client, monkeypatch):
    confirm = AsyncMock()
    monkeypatch.setattr("app.services.commands.task_deletion.task_deletion_service.confirm", confirm)

    response = await hub_client.client.post(
        "/task-hub/items/7/delete", data={"_csrf": "valid", "confirmation": "token", "scope": "occurrence"}
    )

    assert response.status_code == 422
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_decision_preview_routes_to_the_decision_service(hub_client, monkeypatch):
    preview = AsyncMock(return_value={"label": "Принять", "confirmation": "token", "source": "planner", "reason": None})
    monkeypatch.setattr("app.services.commands.task_decisions.task_decision_service.preview", preview)

    response = await hub_client.client.post(
        "/task-hub/items/7/decisions/preview",
        data={"_csrf": "valid", "reference": "approve_plan", "outcome": "accepted"},
    )

    assert response.status_code == 200
    assert preview.await_args.args[:2] == (7, "approve_plan")


@pytest.mark.asyncio
async def test_closure_confirm_routes_to_the_closure_service(hub_client, monkeypatch):
    confirm = AsyncMock(return_value={"status": "done"})
    monkeypatch.setattr("app.services.commands.task_closure.task_closure_service.confirm", confirm)

    response = await hub_client.client.post(
        "/task-hub/items/7/close",
        data={"_csrf": "valid", "confirmation": "token", "confirm": "yes"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/app/task-hub/items/7"
    confirm.assert_awaited_once()


@pytest.mark.asyncio
async def test_all_source_filter_includes_providers_and_passes_their_cursor(hub_client, monkeypatch):
    hub_client.grants.add(("source", hub.ActionType.VIEW))
    listed = AsyncMock(
        return_value={
            "items": [],
            "scope": "mine",
            "source": "all",
            "next_before_id": None,
            "can_team": True,
            "can_manage": True,
            "show_local": True,
            "show_services": True,
        }
    )
    monkeypatch.setattr(hub, "task_list", listed)
    monkeypatch.setattr(hub, "pending_decisions", AsyncMock(return_value={"items": [], "total": 0}))
    items = AsyncMock(return_value=({"items": []}, {"state": "available", "items": [], "next_cursor": None}))
    monkeypatch.setattr(hub, "source_items", items)

    response = await hub_client.client.get("/task-hub?source=all&source_cursor=page-2")

    assert response.status_code == 200
    items.assert_awaited_once_with(cursor="page-2")


@pytest.mark.asyncio
async def test_services_filter_does_not_query_local_tasks(monkeypatch):
    session = FakeSession()
    monkeypatch.setattr(hub, "async_session_maker", lambda: session)
    monkeypatch.setattr(hub.task_service, "action_actor", AsyncMock(return_value=(4, 8, "member")))
    monkeypatch.setattr(hub.task_service, "visibility", staticmethod(lambda *_a: True))
    monkeypatch.setattr(hub.task_service, "filter_list", staticmethod(lambda query, _identity, view: (query, view)[0]))
    monkeypatch.setattr(hub.task_service, "project_for_actor", AsyncMock())
    monkeypatch.setattr(hub, "can_manage_tasks", lambda: True)

    page = await hub.task_list(source="services")

    hub.task_service.project_for_actor.assert_not_awaited()
    assert page["items"] == [] and page["show_local"] is False and page["show_services"] is True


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
        "/task-hub/items/7/schedule/preview", data={"_csrf": "valid", "revision": "2", "enabled": "yes"}
    )
    assert preview.status_code == 200
    configure.assert_not_awaited()

    confirmed = await hub_client.client.post(
        "/task-hub/items/7/schedule",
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
        "tabs": (("hub", "Задачи", "/app/task-hub"), ("calendar", "Календарь", "/app/task-hub/calendar")),
        "active_tab": "hub",
        "perms": NS(can=lambda _resource, _action: True),
        "csrf": "token",
    }


def test_hub_template_exposes_scope_views_labels_and_decisions():
    env = _templates()
    context = _tab_context()
    context.update(
        page={
            "items": [],
            "scope": "mine",
            "source": "all",
            "next_before_id": None,
            "can_team": True,
            "can_manage": True,
            "show_local": True,
            "show_services": True,
        },
        decisions={"items": [], "total": 0},
        projection=None,
        sources=None,
        can_create=True,
        can_delegate=False,
    )

    html = env.get_template("web/task_hub.html").render(**context)

    assert "Ждут моего решения" in html
    assert "scope=team" in html and "Календарь" in html and "Из сервисов" in html
    assert "/app/task-hub/new" in html


def test_hub_template_labels_provider_items_and_keeps_their_paging():
    env = _templates()
    context = _tab_context()
    context.update(
        page={
            "items": [],
            "scope": "mine",
            "source": "services",
            "next_before_id": None,
            "can_team": True,
            "can_manage": True,
            "show_local": False,
            "show_services": True,
        },
        decisions={"items": [], "total": 0},
        sources={"selected_connection_id": 2},
        projection={
            "state": "available",
            "items": [
                {"title": "Согласовать счёт", "url": "https://portal.example/task/9", "status_label": "В работе"}
            ],
            "next_cursor": "page-2",
        },
        can_create=True,
        can_delegate=False,
    )

    html = env.get_template("web/task_hub.html").render(**context)

    assert "Согласовать счёт" in html
    assert 'href="https://portal.example/task/9"' in html and 'rel="noopener noreferrer"' in html
    assert "source_cursor=page-2" in html
    assert "Задачи пока нет" not in html


def test_detail_template_shows_steps_labels_and_confirmed_actions():
    env = _templates()
    context = _tab_context()
    context.update(
        task={
            **_task(1).model_dump(),
            "status_label": "К выполнению",
            "visibility_label": "Личная",
            "href": "/app/task-hub/items/1",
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
    assert "/app/task-hub/items/1/delete/preview" in html
    assert "/app/task-hub/items/1/run" in html
    assert "Ждут моего решения" in html


def test_detail_template_hides_mutations_without_an_authorized_action():
    env = _templates()
    context = _tab_context()
    context.update(
        task={
            **_task(1).model_dump(),
            "status_label": "Готово",
            "visibility_label": "Личная",
            "href": "/app/task-hub/items/1",
            "extended_href": None,
            "trigger": None,
            "participants": [],
        },
        actions={"version": 4, "actions": [{"reference": "reopen"}], "pending_decisions": []},
        receipts=[],
        can_manage=True,
    )

    html = env.get_template("web/task_hub_detail.html").render(**context)

    assert "Открыть заново" in html
    assert "/app/task-hub/items/1/delete/preview" not in html
    assert "/app/task-hub/items/1/run" not in html


def test_confirm_template_carries_the_previewed_scope_and_token():
    env = _templates()
    context = _tab_context()
    context.update(
        task_id=1,
        kind="delete",
        heading="Удалить задачу?",
        description="Задача будет скрыта.",
        lines={"Задач в серии": 1},
        action="/app/task-hub/items/1/delete",
        confirmation="token",
        submit="Удалить задачу",
        delete_scope="occurrence",
    )

    html = env.get_template("web/task_hub_confirm.html").render(**context)

    assert 'name="scope" value="occurrence"' in html
    assert 'name="confirmation" value="token"' in html
    assert "Подтверждение действует ограниченное время" in html
