"""Recipient-only history for committed morning-brief links; never authorizes send."""

from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlsplit

from itsdangerous import BadData, URLSafeSerializer

from app.core.config import settings
from app.models import NotificationReceipt
from app.models.managers.tenant_manager import TenantUserManager
from app.services.social.brief_schedule import BRIEF_LINK, MorningBriefSchedule, idempotency_key
from app.services.social.morning_brief import require_actor
from app.services.social.native_brief_intent import NATIVE_EVENT, verify_intent
from app.types import ActionType, NotificationType


@dataclass(frozen=True)
class BriefWindow:
    schedule: MorningBriefSchedule
    original_task_id: int | None
    start: date
    end: date
    occurrence_id: int | None = None

    @property
    def origin(self):
        if self.occurrence_id is not None:
            return NATIVE_EVENT, self.occurrence_id
        return "social_morning_brief", self.original_task_id

    def query(self):
        return {
            "tz": self.schedule.timezone,
            "days": str(self.schedule.days),
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
        }


def _decode(token, *, tenant_id, user_id):
    # The deployed v1 window embeds its original v1 config token. Neither
    # signature by itself is proof this occurrence reached the inbox.
    if not isinstance(token, str) or not 0 < len(token) <= 2048:
        return None
    try:
        value = URLSafeSerializer(settings.SECRET_KEY, salt="social-morning-brief-window-v1").loads(token)
        if (
            not isinstance(value, dict)
            or set(value) != {"tenant_id", "task_id", "user_id", "schedule_token", "start", "end"}
            or any(type(value[key]) is not int or value[key] <= 0 for key in ("tenant_id", "task_id", "user_id"))
            or (value["tenant_id"], value["user_id"]) != (tenant_id, user_id)
            or not isinstance(value["schedule_token"], str)
            or not 0 < len(value["schedule_token"]) <= 2048
        ):
            return None
        schedule = MorningBriefSchedule.from_signed_payload(
            tenant_id, value["task_id"], {"kind": "social_morning_brief", "signed_config": value["schedule_token"]}
        )
        start, end = date.fromisoformat(value["start"]), date.fromisoformat(value["end"])
        if (
            schedule.user_id != user_id
            or (start.isoformat(), end.isoformat()) != (value["start"], value["end"])
            or (end - start).days != schedule.days - 1
        ):
            return None
    except (BadData, TypeError, ValueError):
        return None
    return BriefWindow(schedule, value["task_id"], start, end)


def _decode_published_window(token, *, tenant_id, user_id):
    legacy = _decode(token, tenant_id=tenant_id, user_id=user_id)
    if legacy is not None:
        return legacy
    native = verify_intent(token, tenant_id=tenant_id, user_id=user_id, historical=True)
    if native is None:
        return None
    start, end = native.window
    return BriefWindow(native.schedule, None, start, end, occurrence_id=native.occurrence_id)


def _message_token(event):
    if not isinstance(event.message, str):
        return None
    link = event.message.rsplit(" ", 1)[-1]
    if not 0 < len(link) <= 4096:
        return None
    try:
        parsed = urlsplit(link)
        tokens = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=12).get("brief_token", [])
    except ValueError:
        return None
    if parsed.path == BRIEF_LINK and len(tokens) == 1:
        return tokens[0]
    return None


def _key(window):
    return idempotency_key(window.schedule, start=window.start, end=window.end)


async def delivered_window(tenant_id, user_id, *, notification_id=None, token=None):
    """Verify the exact live personal receipt and the original signed version."""
    require_actor(tenant_id, user_id)
    if (notification_id is None) == (token is None):
        raise PermissionError("brief_history_unavailable")
    if notification_id is not None and (type(notification_id) is not int or not 0 < notification_id <= 2_147_483_647):
        raise PermissionError("brief_history_unavailable")

    requested = _decode_published_window(token, tenant_id=tenant_id, user_id=user_id) if token is not None else None
    if token is not None and requested is None:
        raise PermissionError("brief_history_unavailable")

    members = TenantUserManager()
    memberships = [member for member in await members.web_memberships(user_id) if member.tenant_id == tenant_id]
    if len(memberships) != 1:
        raise PermissionError("brief_history_unavailable")
    grants = await members.member_grants(memberships[0])
    if not all((model, ActionType.VIEW) in grants for model in ("source", "aianalytics")):
        raise PermissionError("brief_history_unavailable")

    rows = await NotificationReceipt.objects.list_for_user(
        user_id,
        notification_id=notification_id,
        notification_type=NotificationType.SYSTEM_UPDATE,
        tenant_id=tenant_id,
        dedup_key=_key(requested) if requested is not None else None,
        limit=1,
    )
    if not rows:
        raise PermissionError("brief_history_unavailable")
    _, event = rows[0]
    if event.tenant_id != tenant_id or event.expires_at is None:
        raise PermissionError("brief_history_unavailable")
    stored_token = _message_token(event)
    if token is not None and stored_token != token:
        raise PermissionError("brief_history_unavailable")
    signed = requested or _decode_published_window(stored_token, tenant_id=tenant_id, user_id=user_id)
    if signed is None or (*signed.origin, _key(signed)) != (
        event.related_entity_type,
        event.related_entity_id,
        event.dedup_key,
    ):
        raise PermissionError("brief_history_unavailable")
    return signed
