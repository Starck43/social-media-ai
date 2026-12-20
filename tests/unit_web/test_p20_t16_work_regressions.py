"""Regression checks for the Today service adapters used by the Work surfaces."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import tenant_context
from app.services.workspace.today import TodayProjection, TodayRepository

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize("tenant, bypass", [(43, False), (42, True)])
async def test_today_adapters_fail_closed_for_wrong_tenant(monkeypatch, tenant, bypass):
    monkeypatch.setattr(tenant_context, "current_tenant_id", lambda: tenant)
    monkeypatch.setattr(tenant_context, "is_bypass", lambda: bypass)
    with pytest.raises(PermissionError, match="planner_scope_denied"):
        await TodayRepository().planner_tasks(42)


@pytest.mark.asyncio
async def test_old_schedule_permission_alone_cannot_read_canonical_tasks():
    repo = SimpleNamespace(planner_tasks=AsyncMock(), followups=AsyncMock(return_value=[]))
    perms = SimpleNamespace(can=lambda resource, action: resource == "agenttask" and action == "view")
    today = TodayProjection(workspace_id=42, user_id=7, perms=perms, repository=repo)
    plan = await today.build_today_plan_section()
    assert not plan.items and not plan.reason
    repo.planner_tasks.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_keeps_its_deadline_and_does_not_grant_chat():
    now = datetime(2026, 12, 2, 10, tzinfo=timezone.utc)
    task = SimpleNamespace(
        id=3,
        tenant_id=42,
        owner_user_id=7,
        canonical_task=True,
        title="Synthetic",
        trigger_exists=True,
        trigger_enabled=True,
        trigger_next=now.replace(hour=11),
        due_at=now.replace(hour=12),
    )
    repo = SimpleNamespace(planner_tasks=AsyncMock(return_value=[task]))
    perms = SimpleNamespace(can=lambda resource, action: resource == "plannertask", can_open_chat=False)
    today = TodayProjection(workspace_id=42, user_id=7, perms=perms, repository=repo, now=now, tz="Europe/Moscow")
    plan = await today.build_today_plan_section()
    (item,) = plan.items
    assert item["time_label"] == "15:00"
    assert item["next_run_label"] == "02.12, 14:00"
    assert "conversation=" not in item["chat_url"]
