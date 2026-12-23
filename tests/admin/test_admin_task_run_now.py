"""Retired operator links require authentication but can never admit a job."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.admin.views import AgentTaskAdmin
from app.models import AgentTask


class _StubRequest:
    def __init__(self, admin_user=None, pks="7"):
        self.state = SimpleNamespace(admin_user=admin_user)
        self.session = {}
        self.query_params = {"pks": pks}

    def url_for(self, name, **kwargs):
        return f"/_stub/{name}"


def _run_now_action():
    return AgentTaskAdmin._run_task_now


def _admin_user(active=True, *, superuser=False):
    return SimpleNamespace(id=42, username="operator", is_active=active, is_superuser=superuser)


async def _fake_task_get(**kwargs):
    return SimpleNamespace(id=kwargs.get("id"), name="demo-task", tenant_id=3)


def _patch_task_get(monkeypatch, seen):
    """A console read that fails closed outside the actor's own workspaces."""

    async def scoped_get(**kwargs):
        from app.core.tenant_context import current_tenant_ids, is_bypass

        seen["bypass"] = is_bypass()
        seen["tenants"] = current_tenant_ids()
        return await _fake_task_get(**kwargs)

    monkeypatch.setattr(AgentTask.objects, "get", scoped_get)


@pytest.mark.asyncio
async def test_a_trusted_active_operator_cannot_replay_an_old_action(monkeypatch):
    admission = AsyncMock()
    seen: dict = {}
    request = _StubRequest(admin_user=_admin_user())
    _patch_task_get(monkeypatch, seen)
    monkeypatch.setattr("app.models.managers.agent_task_manager.AgentTaskManager._admit_task_run", admission)

    await _run_now_action()(AgentTaskAdmin(), request, 7)

    admission.assert_not_called()
    assert request.session["admin_message"]["type"] == "error"
    # A staff operator reads the task inside their own scope, never by bypass:
    # a guessed id from a foreign workspace would resolve to nothing.
    assert seen["bypass"] is False


@pytest.mark.asyncio
async def test_the_owner_reads_the_task_across_workspaces(monkeypatch):
    admission = AsyncMock()
    seen: dict = {}
    _patch_task_get(monkeypatch, seen)
    monkeypatch.setattr("app.models.managers.agent_task_manager.AgentTaskManager._admit_task_run", admission)

    await _run_now_action()(AgentTaskAdmin(), _StubRequest(admin_user=_admin_user(superuser=True)), 7)

    admission.assert_not_called()
    assert seen["bypass"] is True


@pytest.mark.asyncio
async def test_an_absent_or_inactive_operator_is_denied(monkeypatch):
    """Fail closed: no session identity means no dispatch, whatever pks says."""
    admission = AsyncMock()
    seen: dict = {}
    _patch_task_get(monkeypatch, seen)
    monkeypatch.setattr("app.models.managers.agent_task_manager.AgentTaskManager._admit_task_run", admission)

    with pytest.raises(HTTPException) as exc:
        await _run_now_action()(AgentTaskAdmin(), _StubRequest(admin_user=None), 7)
    assert exc.value.status_code == 403
    admission.assert_not_called()

    with pytest.raises(HTTPException) as exc:
        await _run_now_action()(AgentTaskAdmin(), _StubRequest(admin_user=_admin_user(active=False)), 7)
    assert exc.value.status_code == 403
    admission.assert_not_called()
