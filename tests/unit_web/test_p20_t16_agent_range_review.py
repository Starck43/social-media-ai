"""Current calendar input boundaries and historical query isolation."""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import sqlite

from app.core import tenant_context
from app.services.workspace.task_surface import calendar_view
from scripts.migrations.schedule_commands import ScheduleCommands
from tests.shared.legacy_schedules import schedule_rows

__source_only__ = True


def test_retired_schedule_queries_are_absent_from_the_schedule_commands():
    assert not hasattr(ScheduleCommands, "upcoming_effective")
    assert not hasattr(ScheduleCommands, "upcoming_effective_range")


def test_manager_query_retains_context_tenant_guard():
    manager = schedule_rows
    with tenant_context.tenant_scope(42):
        query = manager.get_queryset()
    sql = "\n".join(str(criterion.compile(dialect=sqlite.dialect())) for criterion in query._criterion)
    params = [
        value for criterion in query._criterion for value in criterion.compile(dialect=sqlite.dialect()).params.values()
    ]

    assert "tenant_id" in sql
    assert 42 in params


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [{"month": 0}, {"month": 13}, {"month": True}, {"year": 1899}, {"year": 2100}, {"year": "2026"}],
)
async def test_calendar_rejects_invalid_month_before_reading(values):
    with pytest.raises(ValueError, match="invalid_month"):
        await calendar_view(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["before_planner", "before_event"])
@pytest.mark.parametrize("value", [0, True, "7", -1])
async def test_calendar_rejects_invalid_provider_cursor(cursor, value):
    with pytest.raises(ValueError, match="invalid_cursor"):
        await calendar_view(**{cursor: value})
