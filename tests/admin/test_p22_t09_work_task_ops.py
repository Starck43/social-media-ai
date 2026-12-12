"""No-DB checks for the P22-T09 canonical task operations view."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.exceptions import HTTPException

from app.admin import work_task_ops as module
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_run_admission import TaskRunAdmissionError


class Templates:
    async def TemplateResponse(self, request, template, context):
        self.template, self.context = template, context
        return SimpleNamespace(headers={})


class Form(dict):
    pass


def actor(superuser=False):
    return SimpleNamespace(
        id=7, is_active=True, is_superuser=superuser, has_admin_access=lambda: True, has_perm_for=lambda m, a: True
    )


def make_view():
    return SimpleNamespace(
        is_accessible=lambda request: True,
        _actor=lambda request, action=None: request.state.admin_user,
        _scope=module.WorkTaskOpsAdmin._scope,
        templates=Templates(),
        name="Операции с задачами",
        _admin_ref=SimpleNamespace(base_url="/admin"),
    )


def request(query=None, session=None, user=None):
    return SimpleNamespace(
        state=SimpleNamespace(admin_user=user or actor()),
        query_params=query or {},
        session=session if session is not None else {},
        url_for=lambda name, **kw: f"/admin/{name}",
    )


@pytest.fixture(autouse=True)
def scopes(monkeypatch):
    seen = []

    @contextmanager
    def tenant(tenant_id=None, bypass=False):
        seen.append(("tenant", tenant_id, bypass))
        yield

    @contextmanager
    def perm(user):
        seen.append(("perm", user.id))
        yield

    monkeypatch.setattr(module, "tenant_scope", tenant)
    monkeypatch.setattr(module, "permission_scope", perm)
    monkeypatch.setattr(module, "current_tenant_id", lambda: 4)
    return seen


def test_projection_is_an_allowlist():
    task = SimpleNamespace(id=3, title="t", status="todo", version=2, description="PRIVATE", owner_user_id=9)
    receipts = {"items": [{"run_id": 1, "revision": 2, "status": "done", "replayed": False, "result": {"x": "SECRET"}}]}
    actions = {
        "pending_decisions": [{"reference": "local:1", "source": "local", "label": "l", "reason": "PRIVATE-REASON"}],
        "actions": [{"reference": "run", "label": "Запуск", "href": "/x"}],
    }
    projected = module.project_task(task, SimpleNamespace(revision=2), receipts, actions)
    assert projected["pinned_revision"] == 2
    assert "PRIVATE" not in repr(projected) and "SECRET" not in repr(projected)
    assert set(projected["runs"][0]) == {"run_id", "revision", "status", "replayed"}


@pytest.mark.asyncio
async def test_detail_reads_run_inside_actor_scope_and_hides_unavailable(monkeypatch, scopes):
    monkeypatch.setattr(module.task_service, "get", AsyncMock(side_effect=PlannerUnavailable()))
    with pytest.raises(HTTPException) as caught:
        await module.WorkTaskOpsAdmin.work_tasks(make_view(), request({"task_id": "3"}))
    assert caught.value.status_code == 404
    assert ("perm", 7) in scopes and ("tenant", 4, False) in scopes


@pytest.mark.asyncio
async def test_detail_page_renders_pinned_revision(monkeypatch):
    task = SimpleNamespace(id=3, title="t", status="todo", version=2)
    monkeypatch.setattr(module.task_service, "get", AsyncMock(return_value=task))
    monkeypatch.setattr(
        module.execution_plan_service, "get_reference", AsyncMock(return_value=SimpleNamespace(revision=5))
    )
    monkeypatch.setattr(module.task_run_service, "list_receipts", AsyncMock(return_value={"items": []}))
    monkeypatch.setattr(
        module, "canonical_task_actions", AsyncMock(return_value={"actions": [], "pending_decisions": []})
    )
    page = make_view()
    await module.WorkTaskOpsAdmin.work_tasks(page, request({"task_id": "3"}))
    assert page.templates.context["detail"]["pinned_revision"] == 5
    assert page.templates.context["detail"]["web_href"] == "/web/tasks/3"


async def _post(monkeypatch, form, admit):
    async def verified(request):
        return form

    import app.admin.actions as actions

    monkeypatch.setattr(actions, "verified_action_form", verified)
    monkeypatch.setattr(
        module.execution_plan_service, "get_reference", AsyncMock(return_value=SimpleNamespace(revision=5))
    )
    monkeypatch.setattr(module.task_run_service, "admit_manual", admit)
    req = request()
    response = await module.WorkTaskOpsAdmin.run_submit(make_view(), req)
    return response, req


@pytest.mark.asyncio
async def test_run_goes_through_the_admission_command_with_the_pinned_revision(monkeypatch):
    admit = AsyncMock()
    response, req = await _post(monkeypatch, Form(pks="3", request_key="k1"), admit)
    admit.assert_awaited_once_with(3, expected_revision=5, request_key="k1")
    assert response.status_code == 303 and req.session["admin_message"]["type"] == "success"


@pytest.mark.asyncio
async def test_a_refusal_is_reported_as_a_bounded_code(monkeypatch):
    admit = AsyncMock(side_effect=TaskRunAdmissionError("active_run"))
    _, req = await _post(monkeypatch, Form(pks="3", request_key="k1"), admit)
    assert req.session["admin_message"] == {"type": "error", "message": "Запуск отклонён: active_run"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "form", [Form(pks="x", request_key="k"), Form(pks="3", request_key=""), Form(pks="0", request_key="k")]
)
async def test_malformed_run_input_never_reaches_admission(monkeypatch, form):
    admit = AsyncMock()
    with pytest.raises(HTTPException) as caught:
        await _post(monkeypatch, form, admit)
    assert caught.value.status_code == 422
    admit.assert_not_awaited()


@pytest.mark.parametrize("granted", [set(), {"view"}])
def test_run_requires_the_update_right_not_just_console_access(granted):
    from app.types import ActionType

    user = SimpleNamespace(
        id=7,
        is_active=True,
        has_admin_access=lambda: True,
        has_perm_for=lambda model, action: model == "plannertask" and action.db_value in granted,
    )
    page = SimpleNamespace(is_accessible=lambda request: module.WorkTaskOpsAdmin.is_accessible(None, request))
    req = SimpleNamespace(state=SimpleNamespace(admin_user=user))
    with pytest.raises(HTTPException) as caught:
        module.WorkTaskOpsAdmin._actor(page, req, ActionType.UPDATE)
    assert caught.value.status_code == 403


@pytest.mark.asyncio
async def test_detail_page_offers_console_run_and_list_links(monkeypatch):
    task = SimpleNamespace(id=3, title="t", status="todo", version=2)
    monkeypatch.setattr(module.task_service, "get", AsyncMock(return_value=task))
    monkeypatch.setattr(
        module.execution_plan_service, "get_reference", AsyncMock(return_value=SimpleNamespace(revision=5))
    )
    monkeypatch.setattr(module.task_run_service, "list_receipts", AsyncMock(return_value={"items": []}))
    monkeypatch.setattr(
        module, "canonical_task_actions", AsyncMock(return_value={"pending_decisions": [], "actions": []})
    )
    view = make_view()
    await module.WorkTaskOpsAdmin.work_tasks(view, request({"task_id": "3"}))
    # The console router is mounted, so these hrefs must be absolute and prefix-aware.
    assert view.templates.context["run_url"] == "/admin/work-tasks/run"
    assert view.templates.context["list_url"] == "/admin/work-tasks"


@pytest.mark.asyncio
async def test_confirm_page_cancels_back_to_the_task(monkeypatch):
    from app.admin import actions

    captured = {}

    async def fake_confirm(view, request, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(headers={})

    monkeypatch.setattr(actions, "render_action_confirmation", fake_confirm)
    await module.WorkTaskOpsAdmin.run_confirm(make_view(), request({"pks": "3"}))
    assert captured["cancel_url"] == "/admin/work-tasks?task_id=3"


def test_console_route_names_and_template_links_are_stable():
    from pathlib import Path as _Path

    from fastapi import FastAPI

    from app.admin.setup import setup_admin

    app = FastAPI()
    setup_admin(app)
    names = set()
    for route in app.routes:
        for inner in getattr(getattr(route, "app", None), "routes", []) or []:
            names.add(getattr(inner, "name", ""))
    assert {"view-work_tasks", "view-run_confirm", "view-run_submit", "view-connector_setup"} <= names
    template = _Path("app/templates/sqladmin/work_task_ops.html").read_text()
    # A mounted router cannot mint `admin:` names from inside a template.
    assert "url_for(" not in template
    assert "{{ run_url }}" in template
