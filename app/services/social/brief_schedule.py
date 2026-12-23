"""Morning brief definitions and verification of historical schedules and links.

V1 configuration and publication are retired. The occurrence rehearsal
still binds an existing signed configuration to a specific due time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.tasks.cron import next_run_at

UTC = timezone.utc
BRIEF_LINK = "/digests/morning"


def occurrence_token(tenant_id: int, task_id: int, config_token: str, scheduled_for: datetime) -> str:
    """Sign the occurrence timestamp at job admission so callers cannot edit its window."""
    from itsdangerous import URLSafeSerializer

    from app.core.config import settings

    if (
        type(tenant_id) is not int
        or tenant_id <= 0
        or type(task_id) is not int
        or task_id <= 0
        or not isinstance(config_token, str)
        or not config_token
        or scheduled_for.tzinfo is None
        or scheduled_for.utcoffset() is None
    ):
        raise ValueError("brief_occurrence_invalid")
    return URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-occurrence-v1").dumps(
        {
            "tenant_id": tenant_id,
            "task_id": task_id,
            "config_token": config_token,
            "scheduled_for": scheduled_for.astimezone(UTC).isoformat(),
        }
    )


def verify_occurrence_token(
    token: str,
    *,
    tenant_id: int,
    task_id: int,
    config_token: str,
    scheduled_for: datetime,
) -> bool:
    from itsdangerous import BadSignature, URLSafeSerializer

    from app.core.config import settings

    try:
        decoded = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-occurrence-v1").loads(token)
    except (BadSignature, TypeError):
        return False
    expected = {
        "tenant_id": tenant_id,
        "task_id": task_id,
        "config_token": config_token,
        "scheduled_for": scheduled_for.astimezone(UTC).isoformat(),
    }
    return decoded == expected


@dataclass(frozen=True)
class MorningBriefSchedule:
    tenant_id: int
    user_id: int
    local_time: str
    timezone: str
    days: int
    channel: str = "inbox"
    notify_confirmed: bool = False

    @property
    def cron_expr(self) -> str:
        hour, minute = map(int, self.local_time.split(":"))
        return f"{minute} {hour} * * *"

    @classmethod
    def from_signed_payload(cls, tenant_id: int, task_id: int, payload: object) -> "MorningBriefSchedule":
        """Verify the immutable historical task, recipient and configuration binding."""
        if (
            type(tenant_id) is not int
            or tenant_id <= 0
            or type(task_id) is not int
            or task_id <= 0
            or not isinstance(payload, dict)
            or payload.get("kind") != "social_morning_brief"
            or not isinstance(payload.get("signed_config"), str)
            or set(payload) != {"kind", "signed_config"}
        ):
            raise ValueError("brief_schedule_config_invalid")
        from itsdangerous import BadSignature, URLSafeSerializer

        from app.core.config import settings

        signer = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-schedule-v1")
        try:
            decoded = signer.loads(payload["signed_config"])
        except BadSignature:
            raise ValueError("brief_schedule_config_invalid") from None
        if (
            not isinstance(decoded, dict)
            or set(decoded)
            != {
                "tenant_id",
                "task_id",
                "kind",
                "user_id",
                "local_time",
                "timezone",
                "days",
                "channel",
                "notify_confirmed",
            }
            or decoded.get("kind") != "social_morning_brief"
            or decoded.get("tenant_id") != tenant_id
            or decoded.get("task_id") != task_id
        ):
            raise ValueError("brief_schedule_config_invalid")
        return configure(
            tenant_id,
            decoded.get("user_id"),
            local_time=decoded.get("local_time"),
            timezone_name=decoded.get("timezone"),
            days=decoded.get("days"),
            channel=decoded.get("channel", "inbox"),
            notify_confirmed=decoded.get("notify_confirmed"),
        )


def require_configuring_actor(schedule: MorningBriefSchedule) -> None:
    """Require the recipient to configure their own brief in this workspace."""
    from app.core.permissions import get_current_user, has_permission
    from app.core.tenant_context import current_tenant_id, is_bypass
    from app.types import ActionType

    actor = get_current_user()
    if (
        is_bypass()
        or current_tenant_id() != schedule.tenant_id
        or actor is None
        or actor.id != schedule.user_id
        or not all(has_permission(actor, model, ActionType.VIEW) for model in ("source", "aianalytics"))
        or not has_permission(actor, "agenttask", ActionType.CREATE)
        or not has_permission(actor, "agenttask", ActionType.UPDATE)
    ):
        raise PermissionError("social_brief_schedule_denied")


def schedule_for_task(task) -> MorningBriefSchedule:
    """Verify a current AgentTask definition matches its signed schedule."""
    if getattr(task, "job_type", None) != "social.brief":
        raise ValueError("brief_schedule_task_type_invalid")
    schedule = MorningBriefSchedule.from_signed_payload(task.tenant_id, task.id, task.payload)
    if getattr(task, "cron_expr", None) != schedule.cron_expr:
        raise ValueError("brief_schedule_cron_mismatch")
    return schedule


async def configure_schedule(
    tenant_id: int,
    user_id: int,
    *,
    local_time: str,
    timezone_name: str,
    days: int = 1,
    channel: str = "inbox",
    notify_confirmed: bool = False,
    now: datetime | None = None,
):
    """Refuse callers of the retired signed schedule writer."""
    raise PermissionError("scheduled_delivery_paused")


def configure(
    tenant_id: int,
    user_id: int,
    *,
    local_time: str,
    timezone_name: str,
    days: int = 1,
    channel: str = "inbox",
    notify_confirmed: bool = False,
) -> MorningBriefSchedule:
    """Validate a user's local wall-clock schedule and reporting window."""
    if type(tenant_id) is not int or tenant_id <= 0 or type(user_id) is not int or user_id <= 0:
        raise ValueError("brief_schedule_identity_invalid")
    if (
        not isinstance(local_time, str)
        or len(local_time) != 5
        or local_time[2] != ":"
        or not local_time[:2].isdigit()
        or not local_time[3:].isdigit()
    ):
        raise ValueError("brief_schedule_time_invalid")
    hour, minute = int(local_time[:2]), int(local_time[3:])
    if hour > 23 or minute > 59:
        raise ValueError("brief_schedule_time_invalid")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ValueError("brief_schedule_timezone_invalid")
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("brief_schedule_timezone_invalid") from None
    if type(days) is not int or not 1 <= days <= 31:
        raise ValueError("brief_schedule_window_invalid")
    if not isinstance(channel, str) or channel not in {"inbox", "telegram", "max"}:
        raise ValueError("brief_schedule_channel_invalid")
    if type(notify_confirmed) is not bool or (channel != "inbox" and not notify_confirmed):
        raise ValueError("brief_schedule_external_confirmation_required")
    return MorningBriefSchedule(tenant_id, user_id, local_time, timezone_name, days, channel, notify_confirmed)


def next_occurrence(schedule: MorningBriefSchedule, *, after: datetime) -> datetime:
    """Return the next UTC occurrence using the existing cron/DST policy."""
    if after.tzinfo is None or after.utcoffset() is None:
        raise ValueError("brief_schedule_aware_time_required")
    return next_run_at(schedule.cron_expr, schedule.timezone, after.astimezone(UTC))


async def delivery_window(session, user_id: int, timezone_name: str, *, now: datetime):
    """Reuse D18's preference and quiet-hours policy for a brief recipient."""
    from app.services.notifications.reminders import reminder_notifications

    return await reminder_notifications.allowed_at(session, user_id, timezone_name, now)


def idempotency_key(schedule: MorningBriefSchedule, *, start, end) -> str:
    """Stable per-user, per-window key for durable queue/receipt deduplication."""
    material = f"social-morning-brief:v1:{schedule.tenant_id}:{schedule.user_id}:{start}:{end}"
    return "social-morning-brief:" + sha256(material.encode("utf-8")).hexdigest()


def verify_report_token(token: str, *, task, user_id: int) -> tuple[date, date] | None:
    """Verify the signed frozen window embedded in an inbox/external link."""
    from itsdangerous import BadSignature, URLSafeSerializer

    from app.core.config import settings

    if not isinstance(token, str) or len(token) > 2048:
        return None
    try:
        value = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-window-v1").loads(token)
    except BadSignature:
        return None
    try:
        schedule = schedule_for_task(task)
    except ValueError:
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"tenant_id", "task_id", "user_id", "schedule_token", "start", "end"}
        or value["tenant_id"] != task.tenant_id
        or value["task_id"] != task.id
        or value["user_id"] != user_id
        or value["schedule_token"] != task.payload.get("signed_config")
    ):
        return None
    try:
        start, end = date.fromisoformat(value["start"]), date.fromisoformat(value["end"])
    except (TypeError, ValueError):
        return None
    if (end - start).days != schedule.days - 1:
        return None
    return start, end


def report_window_from_message(event, *, task, user_id: int) -> tuple[date, date] | None:
    """Extract and verify the server-signed window from a generic link message."""
    from urllib.parse import parse_qs

    message_link = (event.message or "").rsplit(" ", 1)[-1]
    if len(message_link) > 4096:
        return None
    try:
        parsed = urlsplit(message_link)
        tokens = parse_qs(parsed.query).get("brief_token", [])
    except ValueError:
        return None
    if parsed.path != BRIEF_LINK or len(tokens) != 1:
        return None
    return verify_report_token(tokens[0], task=task, user_id=user_id)


async def publish_dispatch(
    schedule: MorningBriefSchedule,
    *,
    task_id: int,
    task_config_token: str,
    scheduled_for: datetime,
) -> int | None:
    """V1 signatures authenticate existing history but cannot publish new windows."""
    return None
