"""Historical form input and search activation; no database or platform calls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.shared import legacy_task_forms as tasks
from tests.shared import legacy_web_form

__source_only__ = True


@pytest.mark.parametrize(
    "collection",
    [
        {"queries": ["coffee"]},
        {"discovery": {"queries": ["coffee"], "communities": True}},
    ],
)
async def test_discovery_query_plan_can_activate_without_existing_sources(monkeypatch, collection):
    rows = AsyncMock(return_value=[])
    manager = SimpleNamespace(filter=lambda **kwargs: SimpleNamespace(values=lambda *args: SimpleNamespace(rows=rows)))
    monkeypatch.setattr(legacy_web_form, "Source", SimpleNamespace(id=1, objects=manager))
    plan = {"task_plan": {"source_scope": "discovery", "collection": collection}}
    assert await legacy_web_form._can_activate(9, "analyze", [], None, payload=plan) is None
    rows.assert_not_awaited()
    assert await legacy_web_form._can_activate(9, "analyze", [], None, payload={}) is not None
    rows.assert_awaited_once()


def test_explicit_rolling_window_can_replace_fixed_collection_dates():
    plan = tasks._task_plan_from_form(
        "Research",
        ["vk"],
        "selected",
        [10],
        2,
        "analyze",
        "@once",
        {
            "collection": {"date_window": {"start": "2026-01-01", "end": "2026-01-02"}},
            "cli_dates": {"start_date": "2026-01-01", "end_date": "2026-01-02"},
        },
        "rolling",
        3,
    )
    assert plan["window"] == {"type": "rolling", "days": 3}
    assert "date_window" not in plan["collection"]
