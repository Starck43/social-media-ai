"""Cron helpers built on croniter (5-field expressions, tz-aware)."""

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from croniter import croniter

from app.core.config import settings

DOW_RU = ["", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def resolve_tz(tenant: object | None = None) -> str:
    """Cron timezone for a workspace: its own zone wins, the setting is the fallback.

    The single entry point for "which zone is this workspace's cron in". A task
    is scheduled when `next_run_at` is computed AND re-advanced after every
    fire, so all writers must agree: mixing a per-workspace zone at creation
    with the global setting in the runner silently moves the schedule by the
    offset between them after the first run.

    `SCHEDULER_TIMEZONE` stays meaningful as the fallback for a workspace with
    no zone of its own, and for code that has no tenant at hand (a workspace
    that was deleted mid-tick, a bootstrap before the row is readable).
    """
    tz = getattr(tenant, "timezone", None)
    return tz or settings.SCHEDULER_TIMEZONE


def _field(value: str) -> str:
    """Normalize a numeric cron field for display, falling back to raw value."""
    return f"{int(value):02d}" if value.isdigit() else value


def _expand_dow(dow: str) -> list[int]:
    """Expand a 5-field cron day-of-week spec (e.g. '1-5', '1,3,5', '0') into sorted 1..7 ints."""
    days: set[int] = set()
    for part in dow.split(","):
        token = part.strip()
        if not token:
            return []
        if "-" in token:
            bounds = token.split("-", 1)
            if not (bounds[0].isdigit() and bounds[1].isdigit()):
                return []
            start, end = int(bounds[0]), int(bounds[1])
            if start < 0 or start > 7 or end < 0 or end > 7:
                return []
            norm_start = 7 if start == 0 else start
            norm_end = 7 if end == 0 else end
            if norm_start <= norm_end:
                days.update(range(norm_start, norm_end + 1))
            else:
                days.update(range(norm_start, 8))
                days.update(range(1, norm_end + 1))
        elif token.isdigit():
            val = int(token)
            if val < 0 or val > 7:
                return []
            days.add(7 if val == 0 else val)
        else:
            return []
    return sorted(days)


def cron_to_human(cron_expr: str | None) -> str:
    """Convert a cron expression to a human-readable Russian string."""
    if not cron_expr:
        return "—"
    if cron_expr == "@once":
        return "Разово"
    parts = cron_expr.split()
    if len(parts) != 5:
        return cron_expr
    minute, hour, day_of_month, month, dow = parts
    if minute == "0" and hour.startswith("*/"):
        n = hour[2:]
        return f"Каждые {n} ч"
    if day_of_month == "*" and month == "*" and dow == "*":
        return f"Ежедневно в {_field(hour)}:{_field(minute)}"
    if day_of_month == "*" and month == "*" and dow != "*":
        expanded = _expand_dow(dow)
        clock = f"{_field(hour)}:{_field(minute)}"
        if expanded == [1, 2, 3, 4, 5]:
            return f"По будням в {clock}"
        if expanded == [6, 7]:
            return f"По выходным в {clock}"
        if expanded == [1, 2, 3, 4, 5, 6, 7]:
            return f"Ежедневно в {clock}"
        if len(expanded) == 1:
            return f"Еженедельно ({DOW_RU[expanded[0]]}) в {clock}"
        if expanded:
            days = ", ".join(DOW_RU[d] for d in expanded)
            return f"{days} в {clock}"
        return f"Еженедельно ({dow}) в {clock}"
    if day_of_month != "*" and month == "*" and dow == "*":
        return f"Ежемесячно {day_of_month}-го в {_field(hour)}:{_field(minute)}"
    if day_of_month != "*" and month != "*" and dow == "*" and minute.isdigit() and hour.isdigit():
        # A one-time fire (`0 9 16 6 *`) is a date, not a monthly rule. It
        # stays a valid cron — VK limits the year — but the owner reads it as
        # the day it will run.
        try:
            return f"Один раз {int(day_of_month):02d}.{int(month):02d} в {int(hour):02d}:{int(minute):02d}"
        except ValueError:
            return cron_expr
    return cron_expr


def validate_cron(cron_expr: str) -> bool:
    """Return True if cron expression is valid (5-field) or @once."""
    if cron_expr == "@once":
        return True
    try:
        croniter(cron_expr, datetime.now(timezone.utc))
        return True
    except (ValueError, KeyError):
        return False


def next_run_at(cron_expr: str, tz_name: str, after: Optional[datetime] = None) -> datetime:
    """Next fire time for cron_expr in tz_name; returns tz-aware UTC datetime.

    `@once` is a valid schedule everywhere else (`validate_cron`, `cron_to_human`,
    the runner), so it is resolved here too: when it fires next, a minute from
    now. Rejecting it with croniter's "exactly 5 columns" error made one-off
    tasks impossible from any caller that used this helper.
    """
    base = after or datetime.now(timezone.utc)
    if cron_expr == "@once":
        return base + timedelta(minutes=1)
    tz = ZoneInfo(tz_name)
    itr = croniter(cron_expr, base.astimezone(tz))
    return itr.get_next(datetime).astimezone(timezone.utc)
