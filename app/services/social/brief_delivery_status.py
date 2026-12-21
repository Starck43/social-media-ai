"""Read the current actor's Inbox schedule and signed publication, never send."""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import MorningBriefSettings, NotificationReceipt
from app.models.managers.tenant_manager import TenantUserManager
from app.services.notifications.attention import legacy_schedules_available
from app.services.social.brief_history import delivered_window
from app.services.social.brief_schedule import configure, schedule_for_task
from app.services.social.morning_brief import require_actor
from app.services.social.native_brief_intent import NATIVE_EVENT, local_due
from app.types import ActionType, NotificationType


@dataclass(frozen=True)
class InboxDeliveryStatus:
    state: str = "unavailable"
    next_at: datetime | None = None
    saved_at: datetime | None = None
    last_at: datetime | None = None


def _timing(tenant_id, user_id, native, legacy):
    if native is not None:
        if (native.tenant_id, native.user_id) != (tenant_id, user_id) or (legacy and legacy.is_active):
            return "unavailable", None, None
        if not native.enabled and not native.inbox_consent and native.next_due_at is None:
            return "paused", None, None
        due = native.next_due_at
        if not native.enabled or not native.inbox_consent or not isinstance(due, datetime) or due.utcoffset() is None:
            return "unavailable", None, None
        try:
            schedule = configure(
                tenant_id,
                user_id,
                local_time=native.local_time,
                timezone_name=native.timezone_name,
                days=native.days,
            )
            if local_due(schedule, due.astimezone(ZoneInfo(schedule.timezone)).date()) != due:
                return "unavailable", None, None
        except ValueError:
            return "unavailable", None, None
        return "staged", None, due

    # If the canonical name is absent (e.g. a renamed alias), don't infer a due time.
    if legacy is None or legacy.tenant_id != tenant_id:
        return "unavailable", None, None
    try:
        schedule = schedule_for_task(legacy)
    except ValueError:
        return "unavailable", None, None
    if schedule.user_id != user_id or schedule.channel != "inbox":
        return "unavailable", None, None
    if not legacy.is_active:
        return "paused", None, None
    if not settings.SCHEDULER_ENABLED:
        return "off", None, None
    due = legacy.next_run_at
    if not isinstance(due, datetime) or due.utcoffset() is None:
        return "unavailable", None, None
    local = due.astimezone(ZoneInfo(schedule.timezone))
    if local.strftime("%H:%M") != schedule.local_time or local.second or local.microsecond:
        return "unavailable", None, None
    return "active", due, None


async def inbox_status(tenant_id, user_id):
    actor = require_actor(tenant_id, user_id)
    members = TenantUserManager()
    memberships = [member for member in await members.web_memberships(user_id) if member.tenant_id == tenant_id]
    if not actor.is_active or len(memberships) != 1:
        raise PermissionError("brief_status_unavailable")
    grants = await members.member_grants(memberships[0])
    required = {
        ("source", ActionType.VIEW),
        ("aianalytics", ActionType.VIEW),
        ("agenttask", ActionType.CREATE),
        ("agenttask", ActionType.UPDATE),
    }
    if not required.issubset(grants):
        raise PermissionError("brief_status_unavailable")

    async with async_session_maker() as session:
        native = await session.scalar(select(MorningBriefSettings).filter_by(tenant_id=tenant_id, user_id=user_id))
        # Check conflicting live schedules even with native settings. Issued
        # inbox windows are verified independently of current scheduling.
        legacy = None
        if await legacy_schedules_available(session):
            from app.models import AgentTask

            legacy = await session.scalar(
                select(AgentTask).filter_by(tenant_id=tenant_id, name=f"Morning social brief [{user_id}]")
            )
    state, next_at, saved_at = _timing(tenant_id, user_id, native, legacy)
    last_at = None
    receipts = await NotificationReceipt.objects.list_for_user(
        user_id,
        tenant_id=tenant_id,
        notification_type=NotificationType.SYSTEM_UPDATE,
        related_entity_types=("social_morning_brief", NATIVE_EVENT),
        limit=1,
    )
    if receipts:
        _, event = receipts[0]
        try:
            # The same historical reader requires fresh actor/tenant access, the
            # exact personal receipt, dedup key, origin and signed frozen window.
            await delivered_window(tenant_id, user_id, notification_id=event.id)
        except PermissionError:
            pass
        else:
            last_at = event.created_at
    return InboxDeliveryStatus(state, next_at, saved_at, last_at)
