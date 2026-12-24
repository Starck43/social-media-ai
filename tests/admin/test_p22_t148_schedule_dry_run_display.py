"""Behavior of the dry-run column in the registered read-only schedule list."""

import pytest
from fastapi import FastAPI

__source_only__ = True


@pytest.mark.asyncio
@pytest.mark.parametrize(("dry_run", "display"), [(True, "Да"), (False, "Нет")])
async def test_registered_schedule_list_formats_dry_run(dry_run, display):
    from app.admin.setup import setup_admin
    from app.models import AgentTask

    admin = setup_admin(FastAPI())
    (view,) = (item for item in admin._views if getattr(item, "identity", None) == "agent-task")
    assert "dry_run" in view._list_prop_names
    assert view._column_labels["dry_run"] == "Тестовый прогон (dry-run)"

    row = AgentTask(dry_run=dry_run)
    raw, formatted = await view.get_list_value(row, "dry_run")
    assert raw is dry_run
    assert formatted == display
