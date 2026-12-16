"""Read-only scheduling witnesses; no brief writer transfer is authorized."""

__source_only__ = True

from datetime import datetime, timezone

import pytest

from app.services.social.brief_schedule import configure, next_occurrence
from app.services.social.native_brief_intent import next_local_due

UTC = timezone.utc


@pytest.mark.parametrize(
    ("zone", "local_time", "after", "legacy_due", "native_due"),
    [
        (
            "Europe/Kirov",
            "09:00",
            datetime(2025, 12, 15, 0, 3, tzinfo=UTC),
            datetime(2025, 12, 15, 6, tzinfo=UTC),
            datetime(2025, 12, 15, 6, tzinfo=UTC),
        ),
        (
            "Europe/Berlin",
            "02:30",
            datetime(2026, 3, 28, 8, tzinfo=UTC),
            datetime(2026, 3, 29, 1, tzinfo=UTC),
            datetime(2026, 3, 30, 0, 30, tzinfo=UTC),
        ),
        (
            "Europe/Berlin",
            "02:30",
            datetime(2026, 10, 25, 0, 31, tzinfo=UTC),
            datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
            datetime(2026, 10, 26, 1, 30, tzinfo=UTC),
        ),
    ],
)
def test_existing_writers_need_exact_occurrence_compatibility(zone, local_time, after, legacy_due, native_due):
    schedule = configure(
        1, 2, local_time=local_time, timezone_name=zone, days=2, channel="inbox", notify_confirmed=True
    )
    assert next_occurrence(schedule, after=after) == legacy_due
    assert next_local_due(schedule, after) == native_due
