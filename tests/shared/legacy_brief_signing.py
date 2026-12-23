"""Produce historical v1 fixtures for signature, receipt and handback comparisons."""

from datetime import datetime
from urllib.parse import urlencode, urlsplit

from app.services.social.brief_schedule import (
    BRIEF_LINK,
    MorningBriefSchedule,
    configure,
    idempotency_key,
    require_configuring_actor,
)


def as_payload(schedule: MorningBriefSchedule) -> dict[str, object]:
    """JSON-safe schedule metadata suitable for a task-owned config field."""
    return {
        "kind": "social_morning_brief",
        "user_id": schedule.user_id,
        "local_time": schedule.local_time,
        "timezone": schedule.timezone,
        "days": schedule.days,
        "channel": schedule.channel,
        "notify_confirmed": schedule.notify_confirmed,
    }


def signed_payload(schedule: MorningBriefSchedule, task_id: int) -> dict[str, str]:
    """Bind task config to its workspace and recipient with the app signer."""
    if type(task_id) is not int or task_id <= 0:
        raise ValueError("brief_schedule_task_invalid")
    validated = configure(
        schedule.tenant_id,
        schedule.user_id,
        local_time=schedule.local_time,
        timezone_name=schedule.timezone,
        days=schedule.days,
        channel=schedule.channel,
        notify_confirmed=schedule.notify_confirmed,
    )
    require_configuring_actor(validated)
    from itsdangerous import URLSafeSerializer

    from app.core.config import settings

    token = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-schedule-v1").dumps(
        {"tenant_id": validated.tenant_id, "task_id": task_id, **as_payload(validated)}
    )
    return {"kind": "social_morning_brief", "signed_config": token}


def _public_url(path: str) -> str | None:
    from app.core.config import settings

    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    try:
        parsed = urlsplit(base) if base else None
        port = None if parsed is None else parsed.port
    except ValueError:
        return None
    if (
        parsed is None
        or any(ord(char) <= 32 or ord(char) == 127 for char in base)
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        return None
    return f"{parsed.scheme}://{parsed.netloc}{path}"


async def prepare_dispatch(
    schedule: MorningBriefSchedule,
    *,
    task_id: int,
    task_config_token: str,
    scheduled_for: datetime,
) -> dict:
    """Reauthorize and prepare generic link-only content for a worker dispatch.

    ``preview`` rechecks the current actor and source rights, including at
    dispatch time. This function returns no evidence text and grants no send
    permission; the caller still needs a separately authorized notification
    delivery record and durable sender.
    """
    from app.services.social.morning_brief import preview

    if scheduled_for.tzinfo is None or scheduled_for.utcoffset() is None:
        raise ValueError("brief_schedule_aware_time_required")
    brief = await preview(
        schedule.tenant_id,
        schedule.user_id,
        days=schedule.days,
        now=scheduled_for,
        timezone_name=schedule.timezone,
    )
    link = (
        BRIEF_LINK
        + "?"
        + urlencode(
            {
                "tz": schedule.timezone,
                "days": str(schedule.days),
                "start": brief.start.isoformat(),
                "end": brief.end.isoformat(),
            }
        )
    )
    from itsdangerous import URLSafeSerializer

    from app.core.config import settings

    window_token = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-window-v1").dumps(
        {
            "tenant_id": schedule.tenant_id,
            "task_id": task_id,
            "user_id": schedule.user_id,
            "schedule_token": task_config_token,
            "start": brief.start.isoformat(),
            "end": brief.end.isoformat(),
        }
    )
    link = f"{link}&brief_token={urlencode({'token': window_token}).split('=', 1)[1]}"
    external_link = _public_url(link)
    return {
        "title": "Утренний обзор готов",
        "message": f"Откройте обзор: {external_link or link}",
        "link": link,
        "external_link_available": external_link is not None,
        "dedup_key": idempotency_key(schedule, start=brief.start, end=brief.end),
        "generated_at": brief.generated_at,
    }
