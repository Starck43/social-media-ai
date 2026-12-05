"""Pure checks for the «Move to tomorrow» deadline rule (P22-T41 audit finding 3)."""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services.workspace.task_hub import tomorrow_deadline

__source_only__ = True

MOSCOW = ZoneInfo("Europe/Moscow")
UTC = ZoneInfo("UTC")
# 2026-12-03 22:30 UTC is already 2026-12-04 01:30 in Moscow: the two zones disagree on "tomorrow".
NOW = datetime(2026, 12, 3, 22, 30, tzinfo=timezone.utc)


def _task(*, tz, due_at=None, due_date=None):
    return SimpleNamespace(timezone=tz, due_at=due_at, due_date=due_date)


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        # An overdue timed deadline keeps its local clock time on tomorrow, not deadline + 1 day.
        (
            _task(tz="Europe/Moscow", due_at=datetime(2026, 11, 1, 18, 0, tzinfo=MOSCOW)),
            (datetime(2026, 12, 5, 18, 0, tzinfo=MOSCOW), None),
        ),
        # A far-future timed deadline is replaced by the same tomorrow, not pushed further away.
        (
            _task(tz="Europe/Moscow", due_at=datetime(2027, 1, 10, 9, 0, tzinfo=MOSCOW)),
            (datetime(2026, 12, 5, 9, 0, tzinfo=MOSCOW), None),
        ),
        (_task(tz="Europe/Moscow", due_date=date(2026, 11, 20)), (None, date(2026, 12, 5))),
        (_task(tz="Europe/Moscow"), (None, date(2026, 12, 5))),
        # The calendar day comes from the task zone: UTC is still on 2026-12-03 at NOW.
        (_task(tz="UTC"), (None, date(2026, 12, 4))),
        # A missing zone falls back to UTC instead of failing the action.
        (
            _task(tz=None, due_at=datetime(2026, 12, 1, 8, 0, tzinfo=UTC)),
            (datetime(2026, 12, 4, 8, 0, tzinfo=UTC), None),
        ),
    ],
)
def test_tomorrow_deadline_replaces_the_deadline_in_the_task_timezone(task, expected):
    assert tomorrow_deadline(task, now=NOW) == expected
