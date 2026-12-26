"""Regression: a staff task action cannot fetch/dispatch a foreign workspace task."""

import secrets
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.admin.views import AgentTaskAdmin
from app.core.permissions import operator_permission_scope, permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass, tenant_scope
from app.types import ActionType
from tests.shared.legacy_task_creation import create_legacy_schedule
from tests.shared.maintenance_storage import observed_sql

pytestmark = pytest.mark.tenancy
pytest_plugins = ("tests.jobs.test_p22_t03_execution_plan_db",)


@contextmanager
def _trusted_setup():
    """Use trusted bootstrap scopes only to arrange isolated database records."""
    with tenant_scope(bypass=True), operator_permission_scope():
        yield


def _name(prefix):
    return f"{prefix}-{secrets.token_hex(5)}"


async def _task(tenant, label):
    with _trusted_setup():
        return await create_legacy_schedule(
            tenant_id=tenant.id,
            name=_name(label),
            cron_expr="0 9 * * *",
            job_type="collect",
        )


class _Actor:
    id = 987321
    is_active = True
    is_superuser = False

    def has_admin_access(self):
        return True

    def model_permissions(self, model_name):
        return {ActionType.UPDATE} if model_name.lower() == "agenttask" else set()

    def has_perm_for(self, model_name, action):
        return action in self.model_permissions(model_name)


class _Request:
    def __init__(self, task_id, actor):
        self.state = SimpleNamespace(admin_user=actor)
        self.session = {}
        self.query_params = {"pks": str(task_id)}

    def url_for(self, name, **kwargs):
        return f"/_stub/{name}"


def _unwrapped_action():
    """The executor behind the CSRF-checked POST, not the GET confirmation."""
    return AgentTaskAdmin._run_task_now


@pytest.mark.asyncio
async def test_staff_retired_bookmark_never_distinguishes_own_and_foreign_tasks(workspace, monkeypatch):
    workspace_a, workspace_b = workspace.tenants
    task_a = await _task(workspace_a, "own-task")
    task_b = await _task(workspace_b, "foreign-task")
    actor = _Actor()
    member_grants = frozenset({("agenttask", ActionType.UPDATE)})
    admission = AsyncMock()
    monkeypatch.setattr("app.models.managers.job_manager.JobManager.enqueue", admission)
    action = _unwrapped_action()

    with (
        tenant_scope(workspace_a.id),
        permission_scope(actor, member_grants=member_grants),
        observed_sql() as statements,
    ):
        # A guessed foreign ID must not produce a hint, even for staff with UPDATE.
        foreign = _Request(task_b.id, actor)
        await action(AgentTaskAdmin(), foreign, task_b.id)
        assert not foreign.session
        admission.assert_not_called()

        own = _Request(task_a.id, actor)
        response = await action(AgentTaskAdmin(), own, task_a.id)
        assert response.status_code == 303
        assert current_tenant_id() == workspace_a.id and not is_bypass()
        assert not own.session and not statements

    admission.assert_not_called()


@pytest.mark.asyncio
async def test_owner_retired_bookmark_does_not_disclose_a_foreign_task(workspace, monkeypatch):
    selected, other = workspace.tenants
    task = await _task(other, "other-owner")
    actor = _Actor()
    actor.is_superuser = True
    request = _Request(task.id, actor)
    admission = AsyncMock()
    monkeypatch.setattr("app.models.managers.job_manager.JobManager.enqueue", admission)
    with tenant_scope(selected.id), permission_scope(actor), observed_sql() as statements:
        response = await AgentTaskAdmin()._run_task_now(request, task.id)
        assert current_tenant_id() == selected.id and not is_bypass()
    assert response.status_code == 303 and not request.session and not statements
    admission.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_an_absent_or_inactive_operator_is_denied(monkeypatch, missing):
    actor = _Actor()
    actor.is_active = False
    request = _Request(7, None if missing else actor)
    admission = AsyncMock()
    monkeypatch.setattr("app.models.managers.job_manager.JobManager.enqueue", admission)
    with observed_sql() as statements, pytest.raises(HTTPException) as exc:
        await AgentTaskAdmin()._run_task_now(request, 7)
    assert exc.value.status_code == 403
    assert not statements and not request.session
    admission.assert_not_called()
