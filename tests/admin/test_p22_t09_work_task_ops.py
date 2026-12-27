"""No-DB checks for the P22-T09 canonical task operations view."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException

from app.admin import work_task_ops as module
from app.admin.csrf import CSRFTokenManager, issue_token, rotate_session_id
from app.core.tenant_context import tenant_scope
from app.services.planner.tasks import PlannerUnavailable
from app.services.task_run_admission import TaskRunAdmissionError


class Templates:
    async def TemplateResponse(self, request, template, context):
        self.template, self.context = template, context
        return SimpleNamespace(headers={})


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


@pytest.fixture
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
async def test_detail_opens_no_nested_scope_for_a_member(monkeypatch, scopes):
    """The console middleware already scoped this request; a second, bare
    `permission_scope(actor)` here is what dropped the member grants."""
    monkeypatch.setattr(module.task_service, "get", AsyncMock(side_effect=PlannerUnavailable()))
    with pytest.raises(HTTPException) as caught:
        await module.WorkTaskOpsAdmin.work_tasks(make_view(), request({"task_id": "3"}))
    assert caught.value.status_code == 404
    assert scopes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("task_id", ["0", "-1", "2147483648", "not-an-id"])
async def test_detail_refuses_out_of_contract_ids_before_lookup(monkeypatch, task_id):
    lookup = AsyncMock()
    monkeypatch.setattr(module.task_service, "get", lookup)
    with pytest.raises(HTTPException) as caught:
        await module.WorkTaskOpsAdmin.work_tasks(make_view(), request({"task_id": task_id}))
    assert caught.value.status_code == 404
    lookup.assert_not_awaited()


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


async def _confirmation(monkeypatch, reference=5):
    view = module.WorkTaskOpsAdmin()
    view._admin_ref = SimpleNamespace(base_url="/admin")
    view.templates = Templates()
    req = request({"pks": "3"})
    req.url = SimpleNamespace(path="/admin/work-tasks/run")
    req.app = SimpleNamespace(state=SimpleNamespace(csrf_manager=CSRFTokenManager("admin-test-only")))
    lookup = AsyncMock(return_value=SimpleNamespace(revision=reference) if reference else None)
    monkeypatch.setattr(module.execution_plan_service, "get_reference", lookup)
    with tenant_scope(4):
        await view.run_confirm(req)
    context = view.templates.context
    fields = {field["name"]: field["value"] for field in context["fields"]}
    fields.update(pks=context["pks"], csrf_token=issue_token(req))
    return view, req, fields


async def _post(monkeypatch, admit):
    view, req, fields = await _confirmation(monkeypatch)
    module.execution_plan_service.get_reference.return_value = SimpleNamespace(revision=6)
    monkeypatch.setattr(module.task_run_service, "admit_manual", admit)
    req.form = AsyncMock(return_value=FormData(fields))
    with tenant_scope(4):
        response = await view.run_submit(req)
    return response, req


@pytest.mark.asyncio
async def test_run_goes_through_the_admission_command_with_the_pinned_revision(monkeypatch):
    admit = AsyncMock()
    response, req = await _post(monkeypatch, admit)
    key = admit.await_args.kwargs["request_key"]
    assert len(key) == 32
    admit.assert_awaited_once_with(3, expected_revision=5, request_key=key)
    assert response.status_code == 303 and req.session["admin_message"]["type"] == "success"


@pytest.mark.asyncio
async def test_a_refusal_is_reported_as_a_bounded_code(monkeypatch):
    admit = AsyncMock(side_effect=TaskRunAdmissionError("active_run"))
    _, req = await _post(monkeypatch, admit)
    assert req.session["admin_message"] == {"type": "error", "message": "Запуск отклонён: active_run"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "x",
        "0",
        "4",
        "empty",
        "forged",
        "duplicate",
        "key",
        "csrf",
        "actor",
        "workspace",
        "session",
        "expired",
        "revoked",
    ],
)
async def test_invalid_confirmation_never_reaches_admission(monkeypatch, change):
    view, req, fields = await _confirmation(monkeypatch)
    admit = AsyncMock()
    monkeypatch.setattr(module.task_run_service, "admit_manual", admit)
    status = 403
    if change in {"x", "0", "4"}:
        fields["pks"] = change
        if change != "4":
            status = 422
    elif change == "empty":
        fields["receipt"] = ""
        status = 422
    elif change == "forged":
        fields["receipt"] = "invalid"
    elif change == "duplicate":
        fields = [*fields.items(), ("receipt", fields["receipt"])]
        status = 422
    elif change == "key":
        fields["request_key"] = "k"
        status = 422
    elif change == "csrf":
        fields["csrf_token"] = "invalid"
    elif change == "actor":
        req.state.admin_user.id += 1
    elif change == "session":
        rotate_session_id(req)
        fields["csrf_token"] = issue_token(req)
    elif change == "expired":
        import time

        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 301)
    elif change == "revoked":
        req.state.admin_user.has_perm_for = lambda model, action: action.db_value == "view"
    req.form = AsyncMock(return_value=FormData(fields))
    with tenant_scope(8 if change == "workspace" else 4), pytest.raises(HTTPException) as caught:
        await view.run_submit(req)
    assert caught.value.status_code == status
    admit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unpublished_plan_cannot_be_confirmed(monkeypatch):
    with pytest.raises(HTTPException) as caught:
        await _confirmation(monkeypatch, reference=None)
    assert caught.value.status_code == 409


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
    view, _, fields = await _confirmation(monkeypatch)
    context = view.templates.context
    assert context["cancel_url"] == "/admin/work-tasks?task_id=3"
    assert "№3" in context["title"] and "версия плана 5" in context["message"]
    assert set(fields) == {"receipt", "pks", "csrf_token"}
    assert context["fields"][0]["type"] == "hidden"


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


def _member_services(monkeypatch, user, seen=None):
    """Fakes that ask the *real* permission layer, exactly like the T07 services."""
    from app.core.permissions import has_permission
    from app.types import ActionType

    async def get(task_id):
        allowed = has_permission(user, "plannertask", ActionType.VIEW)
        if seen is not None:
            seen.append(allowed)
        if not allowed:
            raise PermissionError("planner_denied")
        return SimpleNamespace(id=task_id, title="t", status="todo", version=2)

    async def receipts(task_id, limit=20, before_id=None):
        allowed = has_permission(user, "plannertask", ActionType.VIEW)
        if seen is not None:
            seen.append(allowed)
        if not allowed:
            raise PermissionError("task_view_denied")
        return {"items": []}

    monkeypatch.setattr(module.task_service, "get", get)
    monkeypatch.setattr(module.task_run_service, "list_receipts", receipts)
    monkeypatch.setattr(
        module.execution_plan_service, "get_reference", AsyncMock(return_value=SimpleNamespace(revision=5))
    )
    monkeypatch.setattr(
        module, "canonical_task_actions", AsyncMock(return_value={"actions": [], "pending_decisions": []})
    )


@pytest.mark.asyncio
async def test_member_detail_keeps_the_middleware_workspace_grants(monkeypatch):
    """Real `permission_scope` and real `has_permission`: a member's own task renders.

    The scope opened here is the one `AdminScopeMiddleware` installs for a console
    member; a nested bare `permission_scope(actor)` used to drop those grants.
    """
    from app.core.permissions import permission_scope, workspace_grants
    from app.core.tenant_context import tenant_scope

    user = actor()
    checked = []
    _member_services(monkeypatch, user, checked)

    view = make_view()
    with tenant_scope(4), permission_scope(user, member_grants=workspace_grants("manager")):
        await module.WorkTaskOpsAdmin.work_tasks(view, request({"task_id": "3"}))
    assert checked == [True, True]
    assert view.templates.context["detail"]["id"] == 3


@pytest.mark.asyncio
async def test_superuser_detail_binds_the_session_workspace_without_the_bypass(monkeypatch):
    """The console runs a superuser under the platform bypass, which the planner
    services refuse; the session workspace is bound with its membership grants.
    """
    from app.admin.scope import AdminScopeMiddleware
    from app.core.permissions import has_permission, workspace_grants
    from app.core.tenant_context import is_bypass, tenant_scope
    from app.types import ActionType

    user = actor(superuser=True)
    seen = {}

    async def memberships(actor_, wanted_id=None, only_active=True):
        seen["wanted"] = wanted_id
        return [(4, workspace_grants("manager"))]

    async def get(task_id):
        seen["bypass"] = is_bypass()
        seen["may_view"] = has_permission(user, "plannertask", ActionType.VIEW)
        return SimpleNamespace(id=task_id, title="t", status="todo", version=2)

    monkeypatch.setattr(AdminScopeMiddleware, "_memberships", memberships)
    _member_services(monkeypatch, user)
    monkeypatch.setattr(module.task_service, "get", get)

    view = make_view()
    with tenant_scope(4, bypass=True):
        await module.WorkTaskOpsAdmin.work_tasks(view, request({"task_id": "3"}, session={"app_tenant_id": "4"}))
    assert seen == {"wanted": 4, "bypass": False, "may_view": True}
    assert view.templates.context["detail"]["id"] == 3


@pytest.mark.asyncio
async def test_superuser_without_a_selected_workspace_is_refused(monkeypatch):
    from app.core.tenant_context import tenant_scope

    view = make_view()
    with tenant_scope(4, bypass=True):
        with pytest.raises(HTTPException) as caught:
            await module.WorkTaskOpsAdmin.work_tasks(view, request({"task_id": "3"}, session={}))
    assert caught.value.status_code == 403


@pytest.mark.asyncio
async def test_a_stale_plan_revision_is_a_bounded_refusal(monkeypatch):
    from app.services.execution_plan_contracts import ExecutionPlanError

    admit = AsyncMock(side_effect=ExecutionPlanError("invalid_plan_revision"))
    response, req = await _post(monkeypatch, admit)
    assert response.status_code == 303
    assert req.session["admin_message"] == {"type": "error", "message": "Запуск отклонён: invalid_plan_revision"}
