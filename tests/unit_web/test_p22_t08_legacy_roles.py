"""P22-T08: legacy URL parity per role — redirect only for permitted actors."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.services.planner.tasks import PlannerUnavailable
from app.web import task_surface

__source_only__ = True


class FakePermission:
    def __init__(self, granted):
        self.granted = set(granted)

    def __call__(self, _user, resource, _action):
        return resource in self.granted


class FakeRequest:
    def __init__(self):
        self.state = NS()


ROLES = {
    "owner": {"plannertask", "agenttask", "source"},
    "admin": {"plannertask", "agenttask", "source"},
    "member": {"agenttask"},
    "viewer": set(),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "admin"])
@pytest.mark.parametrize("edit", [False, True])
async def test_permitted_roles_reach_the_canonical_editor(monkeypatch, role, edit):
    project = AsyncMock(return_value=NS(id=2170))
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(ROLES[role]))
    monkeypatch.setattr("app.services.planner.legacy_identity.project_legacy_task", project)
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 5)
    response = await task_surface.legacy_task_link(FakeRequest(), "agent", 2114, edit=edit)
    project.assert_awaited_once_with(5, "agent", 2114)
    expected = "/web/tasks/2170" + ("?edit=1#task-editor-summary" if edit else "")
    assert response.status_code == 302 and response.headers["location"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["member", "viewer"])
async def test_roles_without_task_permission_keep_the_legacy_page(monkeypatch, role):
    project = AsyncMock(return_value=NS(id=2114))
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(ROLES[role]))
    monkeypatch.setattr("app.services.planner.legacy_identity.project_legacy_task", project)
    assert await task_surface.legacy_task_link(FakeRequest(), "agent", 2114, edit=True) is None
    project.assert_not_awaited()


@pytest.mark.asyncio
async def test_unverified_mapping_keeps_the_legacy_page(monkeypatch):
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(ROLES["owner"]))
    monkeypatch.setattr(
        "app.services.planner.legacy_identity.project_legacy_task",
        AsyncMock(side_effect=PlannerUnavailable("legacy_mapping_missing")),
    )
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 5)
    assert await task_surface.legacy_task_link(FakeRequest(), "agent", 2114) is None


@pytest.mark.asyncio
async def test_foreign_task_mapping_is_not_redirected(monkeypatch):
    monkeypatch.setattr(task_surface, "has_permission", FakePermission(ROLES["owner"]))
    monkeypatch.setattr(
        "app.services.planner.legacy_identity.project_legacy_task",
        AsyncMock(side_effect=PermissionError("planner_denied")),
    )
    monkeypatch.setattr("app.core.tenant_context.current_tenant_id", lambda: 5)
    assert await task_surface.legacy_task_link(FakeRequest(), "agent", 2114, edit=True) is None
