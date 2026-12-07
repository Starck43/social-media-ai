"""Per-lane evidence projection and its rendering in the run panel.

`_lane_run_rows` is the only bridge between the persisted `collection_lane_runs`
row and the `summary.lane_runs` template context. A run that hit a cap must
show the applied number and the incomplete-result warning; a legacy row without
a stored cap keeps the generic warning instead of inventing "None".
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.models import CollectionLaneRun
from app.web import tasks

ROOT = Path(__file__).resolve().parents[2]


class _LaneQuery:
    """The `filter(...).order_by(...)` chain, awaited for its rows."""

    def __init__(self, rows):
        self.rows = rows
        self.kwargs: dict = {}
        self.ordering: tuple = ()

    def filter(self, **kwargs):
        self.kwargs = kwargs
        return self

    def order_by(self, *ordering):
        self.ordering = ordering
        return self

    def __await__(self):
        async def _resolve():
            return self.rows

        return _resolve().__await__()


def _lane(**overrides):
    row = {
        "lane_id": "wall:vk:7",
        "lane_type": "wall_posts",
        "query": None,
        "fetched": 10,
        "limit_count": None,
        "selected": 8,
        "needs_review": 1,
        "rejected": 1,
        "limit_reached": False,
        "error_code": None,
        "unsupported_reason": None,
    }
    row.update(overrides)
    return SimpleNamespace(**row)


def _install_rows(monkeypatch, rows):
    query = _LaneQuery(rows)
    monkeypatch.setattr(
        CollectionLaneRun,
        "objects",
        SimpleNamespace(filter=lambda **kwargs: query.filter(**kwargs)),
    )
    return query


@pytest.mark.asyncio
async def test_the_projection_preserves_the_persisted_limit_evidence(monkeypatch):
    """`limit_count` and `limit_reached` reach the template context unchanged."""
    reached = _lane(fetched=120, limit_count=120, limit_reached=True)
    legacy = _lane(lane_id="wall:vk:8", fetched=40, limit_reached=True)
    del legacy.limit_count
    query = _install_rows(monkeypatch, [reached, legacy])

    rows = await tasks._lane_run_rows(SimpleNamespace(id=31))

    assert query.kwargs == {"job_id": 31}
    assert len(query.ordering) == 1 and query.ordering[0] is CollectionLaneRun.id
    assert rows[0]["limit_count"] == 120
    assert rows[0]["limit_reached"] is True
    assert rows[0]["fetched"] == 120
    assert rows[0]["lane_type"] == "wall_posts"
    assert rows[1]["limit_count"] is None, "a legacy row reads as an absent cap, not zero"
    assert rows[1]["limit_reached"] is True
