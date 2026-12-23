"""Read the current actor's Inbox schedule and signed publication, never send."""

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.core.database import async_session_maker
from app.models import MorningBriefSettings, NotificationReceipt
from app.models.managers.tenant_manager import TenantUserManager
from app.services.social.brief_history import delivered_window
from app.services.social.brief_schedule import configure
from app.services.social.morning_brief import require_actor
from app.services.social.native_brief_intent import NATIVE_EVENT, local_due
from app.tasks.schedule_storage import legacy_schedules_available
from app.types import ActionType, NotificationType


@dataclass(frozen=True)
class InboxDeliveryStatus:
    state: str = "unavailable"
    next_at: datetime | None = None
    saved_at: datetime | None = None
    last_at: datetime | None = None


def _timing(tenant_id, user_id, native, *, conflict=False):
    """Only a native setting can supply a saved time. Delivery remains suspended."""
    if native is None or conflict:
        return "unavailable", None, None
    if (native.tenant_id, native.user_id) != (tenant_id, user_id):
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
        # Keep the storage seal and conflict fence until contraction. A
        # retired alias cannot supply a timetable or authorize delivery.
        conflict = False
        if await legacy_schedules_available(session) and native is not None:
            from app.models import AgentTask

            conflict = await session.scalar(
                select(
                    select(AgentTask.id)
                    .filter_by(tenant_id=tenant_id, name=f"Morning social brief [{user_id}]", is_active=True)
                    .exists()
                )
            )
    state, next_at, saved_at = _timing(tenant_id, user_id, native, conflict=conflict)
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
