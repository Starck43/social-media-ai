"""Operator view of canonical tasks: pinned plan, runs, pending decisions, run-now (P22-T09).

Reads and the one mutation go through the accepted T07 services under the
signed-in operator's permission/workspace scope. There is no model CRUD here:
edit, decide and delete stay in the previewed, confirmed task surfaces. Output
is an allowlist of ids, statuses and stable references; plan bodies, run
results, decision text and any credential are never projected.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException
from itsdangerous import BadData
from sqladmin import BaseView, expose
from starlette.requests import Request
from starlette.responses import RedirectResponse

from app.admin.csrf import ensure_session_id, get_csrf_manager
from app.admin.scope import AdminScopeMiddleware
from app.core.permissions import permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.services.execution_plan_contracts import ExecutionPlanError
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerConflict, PlannerUnavailable
from app.services.task_execution_plans import execution_plan_service
from app.services.task_run_admission import TaskRunAdmissionError, task_run_service
from app.services.workspace.task_surface import canonical_task_actions
from app.types import ActionType

RUN_LIMIT = 20


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def project_task(task: Any, reference: Any, receipts: Any, actions: Any) -> dict[str, Any]:
    """Allowlisted projection; extra service fields never reach the template."""
    items = _get(receipts, "items", []) or []
    return {
        "id": _get(task, "id"),
        "title": _get(task, "title"),
        "status": _get(task, "status"),
        "version": _get(task, "version"),
        "pinned_revision": _get(reference, "revision") if reference is not None else None,
        "runs": [
            {
                "run_id": _get(item, "run_id"),
                "revision": _get(item, "revision"),
                "status": _get(item, "status"),
                "replayed": bool(_get(item, "replayed", False)),
            }
            for item in items
        ],
        "pending": [
            {"reference": _get(item, "reference"), "source": str(_get(item, "source")), "label": _get(item, "label")}
            for item in (_get(actions, "pending_decisions", []) or [])
        ],
        "actions": [
            {"reference": str(_get(item, "reference")), "label": _get(item, "label")}
            for item in (_get(actions, "actions", []) or [])
        ],
    }


def console_url(view: Any, path: str, **params: Any) -> str:
    """Absolute href inside the console.

    The console router is mounted under ``base_url``, so a URL minted with
    ``url_for("admin:...")`` from a template or a sub-request does not resolve.
    Same rule as ``app/admin/registry.py``.
    """
    admin = getattr(view, "_admin_ref", None) or getattr(type(view), "_admin_ref", None)
    prefix = (getattr(admin, "base_url", "") or "").rstrip("/")
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{prefix}{path}" + (f"?{query}" if query else "")


def _run_task_id(value, status_code: int) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise HTTPException(status_code)
    task_id = int(value)
    if not 0 < task_id < 2**31:
        raise HTTPException(status_code)
    return task_id


def _run_salt(request: Request, actor_id: int, task_id: int) -> str:
    tenant_id = current_tenant_id()
    if not tenant_id:
        raise HTTPException(403, "Выберите доступное рабочее пространство")
    return f"admin-task-run:{tenant_id}:{actor_id}:{task_id}:{ensure_session_id(request)}"


class WorkTaskOpsAdmin(BaseView):
    name = "Операции с задачами"
    name_plural = "Операции с задачами"
    icon = "fa fa-tasks"
    category = "Задачи и операции"
    category_icon = "fa fa-cogs"

    def is_accessible(self, request: Request) -> bool:
        actor = getattr(request.state, "admin_user", None)
        return bool(
            actor
            and actor.is_active
            and actor.has_admin_access()
            and actor.has_perm_for("plannertask", ActionType.VIEW)
        )

    def is_visible(self, request: Request) -> bool:
        return self.is_accessible(request)

    def _actor(self, request: Request, action: ActionType = ActionType.VIEW):
        if not self.is_accessible(request):
            raise HTTPException(403, "Доступ запрещён")
        actor = request.state.admin_user
        if type(getattr(actor, "id", None)) is not int or actor.id <= 0:
            raise HTTPException(403, "Доступ запрещён")
        if not actor.has_perm_for("plannertask", action):
            raise HTTPException(403, "Доступ запрещён")
        return actor

    @staticmethod
    @asynccontextmanager
    async def _scope(request: Request, actor):
        """Run the T07 services under the operator's own workspace scope.

        `/admin` is already bound by `AdminScopeMiddleware` to the selected
        workspace and to that membership's role, so a bare
        `permission_scope(actor)` opened here would *drop* the member grants:
        inside a tenant `has_permission` then answers from the membership alone
        and refuses, which turned every member's own task into a 404.

        The superuser is the one exception. The middleware runs the console with
        the platform bypass, and the planner services reject a bypassed tenant,
        so the workspace named in the session is bound with that membership's
        grants instead.
        """
        if not is_bypass():
            yield
            return
        tenant_id, grants = await WorkTaskOpsAdmin._console_workspace(request, actor)
        with tenant_scope(tenant_id), permission_scope(actor, member_grants=grants):
            yield

    @staticmethod
    async def _console_workspace(request: Request, actor) -> tuple[int, frozenset]:
        """The workspace the superuser selected in the console, plus its grants."""
        try:
            raw = request.session.get("app_tenant_id")
        except (AssertionError, AttributeError):
            raw = None
        try:
            tenant_id = int(raw) if raw is not None and not isinstance(raw, bool) else None
        except (TypeError, ValueError):
            tenant_id = None
        if type(tenant_id) is int and tenant_id > 0:
            memberships = await AdminScopeMiddleware._memberships(actor, wanted_id=tenant_id, only_active=True)
            grants = next((grants for member_id, grants in memberships if member_id == tenant_id), None)
            if grants is not None:
                return tenant_id, grants
        raise HTTPException(403, "Выберите доступное рабочее пространство")

    @expose("/work-tasks", methods=["GET"])
    async def work_tasks(self, request: Request):
        actor = self._actor(request)
        raw = request.query_params.get("task_id", "")
        detail = None
        if raw:
            try:
                task_id = int(raw)
            except ValueError:
                raise HTTPException(404) from None
            if task_id <= 0:
                raise HTTPException(404)
            try:
                async with self._scope(request, actor):
                    task = await task_service.get(task_id)
                    reference = await execution_plan_service.get_reference(task_id)
                    receipts = await task_run_service.list_receipts(task_id, limit=RUN_LIMIT)
                    actions = await canonical_task_actions(task_id)
            except (PlannerUnavailable, PermissionError):
                # One answer for absent and invisible: no existence oracle.
                raise HTTPException(404) from None
            detail = project_task(task, reference, receipts, actions)
            detail["web_href"] = f"/web/tasks/{task_id}"
        response = await self.templates.TemplateResponse(
            request,
            "sqladmin/work_task_ops.html",
            {
                "title": self.name,
                "model_view": self,
                "detail": detail,
                "task_id": raw,
                "run_url": console_url(self, "/work-tasks/run"),
                "list_url": console_url(self, "/work-tasks"),
            },
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @expose("/work-tasks/run", methods=["GET"])
    async def run_confirm(self, request: Request):
        from app.admin.actions import render_action_confirmation

        actor = self._actor(request, ActionType.UPDATE)
        task_id = _run_task_id(request.query_params.get("pks"), 404)
        try:
            async with self._scope(request, actor):
                salt = _run_salt(request, actor.id, task_id)
                reference = await execution_plan_service.get_reference(task_id)
                if reference is None:
                    raise HTTPException(409, "У задачи нет опубликованного плана")
        except (PlannerUnavailable, PermissionError):
            raise HTTPException(404) from None
        receipt = get_csrf_manager(request).serializer.dumps([reference.revision, uuid.uuid4().hex], salt=salt)
        response = await render_action_confirmation(
            self,
            request,
            title=f"Запустить задачу №{task_id}?",
            message=f"К запуску готова версия плана {reference.revision}. Если план изменится, потребуется новое подтверждение.",
            fields=[{"name": "receipt", "type": "hidden", "label": "", "value": receipt}],
            submit_label="Запустить",
            cancel_url=console_url(self, "/work-tasks", task_id=task_id),
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @expose("/work-tasks/run", methods=["POST"])
    async def run_submit(self, request: Request):
        from app.admin.actions import verified_action_form

        actor = self._actor(request, ActionType.UPDATE)
        form = await verified_action_form(request)
        if set(form) != {"pks", "csrf_token", "receipt"} or any(len(form.getlist(name)) != 1 for name in form):
            raise HTTPException(422)
        task_id = _run_task_id(form["pks"], 422)
        receipt = form["receipt"]
        if not isinstance(receipt, str) or not 1 <= len(receipt) <= 1024:
            raise HTTPException(422)
        outcome = {"type": "success", "message": "Запуск принят"}
        try:
            async with self._scope(request, actor):
                salt = _run_salt(request, actor.id, task_id)
                revision, key = get_csrf_manager(request).serializer.loads(receipt, salt=salt, max_age=300)
                # Admission checks the key before the current plan so an exact retry can replay its receipt.
                await task_run_service.admit_manual(task_id, expected_revision=revision, request_key=key)
        except BadData:
            raise HTTPException(403, "Подтвердите запуск заново") from None
        except (PlannerUnavailable, PermissionError):
            raise HTTPException(404) from None
        except TaskRunAdmissionError as error:
            outcome = {"type": "error", "message": f"Запуск отклонён: {error.code}"}
        except ExecutionPlanError as error:
            # Stale pin, closed task or an unusable plan: a bounded refusal with
            # the service's own code, never an unhandled 500.
            message = (
                "План изменился или недоступен. Проверьте задачу и подтвердите запуск заново."
                if str(error) == "plan_revision_unavailable"
                else f"Запуск отклонён: {error}"
            )
            outcome = {"type": "error", "message": message}
        except PlannerConflict:
            outcome = {"type": "error", "message": "Запуск отклонён: нет опубликованного плана или версия устарела"}
        request.session["admin_message"] = outcome
        return RedirectResponse(console_url(self, "/work-tasks", task_id=task_id), status_code=303)
