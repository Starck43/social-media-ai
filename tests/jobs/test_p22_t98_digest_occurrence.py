"""The scheduled instant owns the window, not any admission, worker or retry clock."""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services.digest.subscription_occurrence import DigestOccurrence

__source_only__ = True
UTC = timezone.utc
DUE = datetime(2026, 12, 14, 6, tzinfo=UTC)


def test_delay_and_restart_do_not_consume_the_next_local_day():
    occurrence = DigestOccurrence("day", "Europe/Kirov", DUE)
    enqueued = datetime(2026, 12, 15, 0, 3, tzinfo=UTC)
    assert DUE < enqueued < occurrence.next_due
    assert occurrence.window == (date(2026, 12, 14),) * 2
    assert occurrence.next_due == DUE + timedelta(days=1)
    assert DigestOccurrence("day", "Europe/Kirov", datetime.fromisoformat(DUE.isoformat())) == occurrence


@pytest.mark.parametrize(
    "period, zone, due, start, end, following",
    [
        ("day", "Pacific/Kiritimati", "2026-12-13T19:00", "2026-12-14", "2026-12-14", "2026-12-14T19:00"),
        ("day", "Europe/Berlin", "2026-03-28T08:00", "2026-03-28", "2026-03-28", "2026-03-29T07:00"),
        ("day", "Europe/Berlin", "2026-10-24T07:00", "2026-10-24", "2026-10-24", "2026-10-25T08:00"),
        ("week", "Europe/Kirov", "2026-12-14T06:00", "2026-12-08", "2026-12-14", "2026-12-21T06:00"),
        ("month", "Europe/Kirov", "2026-12-01T06:00", "2026-11-02", "2026-12-01", "2027-01-01T06:00"),
    ],
)
def test_workspace_window_and_next_preset(period, zone, due, start, end, following):
    occurrence = DigestOccurrence(period, zone, datetime.fromisoformat(due + "Z"))
    assert occurrence.window == (date.fromisoformat(start), date.fromisoformat(end))
    assert occurrence.next_due == datetime.fromisoformat(following + "Z")


@pytest.mark.parametrize(
    "period, zone, due",
    [
        ("year", "Europe/Kirov", DUE),
        ("day", "Unknown/Zone", DUE),
        ("day", "Europe/Kirov", DUE.replace(tzinfo=None)),
        ("day", "UTC", DUE),
        ("week", "Europe/Kirov", DUE + timedelta(days=1)),
        ("month", "Europe/Kirov", DUE),
        ("day", "Europe/Kirov", DUE + timedelta(microseconds=1)),
    ],
)
def test_reject_unrecognised_or_drifted_preset(period, zone, due):
    with pytest.raises(ValueError, match="invalid_digest_occurrence"):
        DigestOccurrence(period, zone, due)
