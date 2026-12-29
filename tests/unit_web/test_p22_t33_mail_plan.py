"""P22-T33: a mail plan has no credential pin but must still preview."""

from __future__ import annotations

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.web import task_editor

__source_only__ = True


@pytest.mark.asyncio
async def test_mail_preview_does_not_require_a_source_pin(monkeypatch):
    session = object()
    task = NS(id=7, version=3)
    plan = {
        "bindings": [],
        "steps": [
            {"name": "read", "operation": "messages.read_connected"},
            {"name": "group", "operation": "messages.group_by_sender", "inputs": {"messages": ["read"]}},
        ],
        "trigger": {"type": "once"},
    }
    monkeypatch.setattr(task_editor.task_service, "action_actor", AsyncMock(return_value=(1, 2, "member")))
    monkeypatch.setattr(task_editor.execution_plan_service, "_revision", AsyncMock(return_value=None))
    monkeypatch.setattr(
        task_editor, "mail_plan", AsyncMock(return_value=(plan, [{"name": "Переписка из всех подключённых аккаунтов"}]))
    )
    monkeypatch.setattr(
        task_editor.execution_plan_service,
        "preview",
        AsyncMock(return_value={"runnable": True, "scheduled": False}),
    )

    preview = await task_editor.prepare_plan(session, task, {"task_type": "mail"})

    assert preview["sources"] == ["Переписка из всех подключённых аккаунтов"]
    assert preview["personal_search"] is False
    assert preview["analyze"] is False and preview["digest"] is False
    assert preview["scheduled"] is False
