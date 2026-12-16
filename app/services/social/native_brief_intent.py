"""Local occurrences and the v2 inbox envelope. Issuance is not authorization."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from itsdangerous import BadData, URLSafeSerializer

from app.core.config import settings
from app.services.social.brief_schedule import MorningBriefSchedule, configure
from app.services.social.morning_brief import local_window

UTC = timezone.utc
NATIVE_EVENT = "social_morning_brief_v2"


@dataclass(frozen=True)
class NativeIntent:
    settings_id: int
    revision: int
    occurrence_id: int
    schedule: MorningBriefSchedule
    due_at: datetime
    frozen_window: tuple[date, date] | None = field(default=None, compare=False, repr=False)

    @property
    def window(self) -> tuple[date, date]:
        return self.frozen_window or local_window(self.due_at, self.schedule.timezone, self.schedule.days)


def local_due(schedule, day):
    """Fold 0 for a repeated time; a missing wall time skips that local day."""
    zone = ZoneInfo(schedule.timezone)
    wall = datetime.combine(day, time.fromisoformat(schedule.local_time))
    due = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
    return due if due.astimezone(zone).replace(tzinfo=None) == wall else None


def next_local_due(schedule, after):
    if not isinstance(after, datetime) or after.utcoffset() is None:
        raise ValueError("brief_aware_time_required")
    day = after.astimezone(ZoneInfo(schedule.timezone)).date()
    for offset in range(4):
        due = local_due(schedule, day + timedelta(days=offset))
        if due is not None and due > after:
            return due
    raise ValueError("brief_local_due_unavailable")


def _signer():
    return URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-native-v2")


def sign_intent(intent):
    schedule = intent.schedule
    if schedule.channel != "inbox" or schedule.notify_confirmed is not True:
        raise ValueError("native_brief_consent_required")
    start, end = intent.window
    return _signer().dumps(
        {
            "v": 2,
            "tenant": schedule.tenant_id,
            "user": schedule.user_id,
            "settings": intent.settings_id,
            "revision": intent.revision,
            "slot": intent.occurrence_id,
            "due": intent.due_at.astimezone(UTC).isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "time": schedule.local_time,
            "tz": schedule.timezone,
            "days": schedule.days,
            "channel": "inbox",
            "consent": True,
        }
    )


def verify_intent(token, *, tenant_id, user_id, historical=False):
    if not isinstance(token, str) or not 0 < len(token) <= 2048:
        return None
    try:
        fields = _signer().loads(token)
        if (
            not isinstance(fields, dict)
            or set(fields)
            != {
                "v",
                "tenant",
                "user",
                "settings",
                "revision",
                "slot",
                "due",
                "start",
                "end",
                "time",
                "tz",
                "days",
                "channel",
                "consent",
            }
            or type(fields["v"]) is not int
            or fields["v"] != 2
            or any(
                type(fields[key]) is not int or fields[key] <= 0
                for key in ("tenant", "user", "settings", "revision", "slot")
            )
            or (fields["tenant"], fields["user"]) != (tenant_id, user_id)
            or fields["channel"] != "inbox"
            or fields["consent"] is not True
        ):
            return None
        schedule = configure(
            tenant_id,
            user_id,
            local_time=fields["time"],
            timezone_name=fields["tz"],
            days=fields["days"],
            channel=fields["channel"],
            notify_confirmed=fields["consent"],
        )
        due = datetime.fromisoformat(fields["due"])
        if due.utcoffset() != timedelta(0) or due.astimezone(UTC).isoformat() != fields["due"]:
            return None
        start, end = date.fromisoformat(fields["start"]), date.fromisoformat(fields["end"])
        if (start.isoformat(), end.isoformat()) != (fields["start"], fields["end"]) or (
            end - start
        ).days != schedule.days - 1:
            return None
        # Live publication re-checks wall time and the stored cursor; read-only
        # history should not reinterpret already signed dates after tzdata changes.
        if not historical and (
            local_due(schedule, end) != due or local_window(due, schedule.timezone, schedule.days) != (start, end)
        ):
            return None
        return NativeIntent(fields["settings"], fields["revision"], fields["slot"], schedule, due, (start, end))
    except (BadData, ValueError, OverflowError, TypeError):
        return None
