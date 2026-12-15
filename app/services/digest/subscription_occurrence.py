"""Pinned subscription timing for the native admission rehearsal. No activation or delivery authority."""

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.services.digest.builder import period_bounds
from app.services.digest.subscriptions import PRESETS
from app.tasks.cron import next_run_at


@dataclass(frozen=True)
class DigestOccurrence:
    """One persisted 09:00 prescription. Neither Job.created_at nor retryable Job.run_at is a period key."""

    period: str
    timezone_name: str
    due_at: datetime

    def __post_init__(self):
        if self.period not in PRESETS or not isinstance(self.due_at, datetime) or self.due_at.utcoffset() is None:
            raise ValueError("invalid_digest_occurrence")
        try:
            local = self.due_at.astimezone(timezone.utc).astimezone(ZoneInfo(self.timezone_name))
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("invalid_digest_occurrence") from exc
        if (
            local.time() != time(9)
            or (self.period == "week" and local.weekday() != 0)
            or (self.period == "month" and local.day != 1)
        ):
            raise ValueError("invalid_digest_occurrence")

    @property
    def window(self) -> tuple[date, date]:
        local_date = self.due_at.astimezone(ZoneInfo(self.timezone_name)).date()
        return period_bounds(self.period, local_date)

    @property
    def next_due(self) -> datetime:
        # Advance once from the stored occurrence, even after a multi-day outage.
        due = next_run_at(PRESETS[self.period], self.timezone_name, after=self.due_at)
        return DigestOccurrence(self.period, self.timezone_name, due).due_at
