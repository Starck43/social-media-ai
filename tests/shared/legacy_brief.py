"""Historical signed v1 delivery for isolated comparison and handback tests."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.services.notifications.reminders import ReminderNotifications, _scope

UTC = timezone.utc


class HistoricalBriefNotifications(ReminderNotifications):
    async def _brief_rights(self, session, delivery, event, user, tenant, member, role):
        """Reauthorize signed brief task and live source access at D18 dispatch."""
        from types import SimpleNamespace

        from app.services.social.brief_schedule import report_window_from_message, schedule_for_task
        from app.tasks.schedule_storage import delivery_paused, legacy_schedules_available

        if (
            user is None
            or tenant is None
            or member is None
            or role is None
            or event.tenant_id != _scope()
            or delivery.tenant_id != _scope()
        ):
            return None
        now = datetime.now(UTC)
        if event.expires_at is not None and event.expires_at <= now:
            return None
        # The signed v1 token is bound to its original schedule. A Task or
        # historical inbox receipt cannot authorize a new external delivery.
        if delivery_paused("social.brief") or not await legacy_schedules_available(session):
            return None
        from tests.shared.legacy_schedules import AgentTask

        task = await session.scalar(
            select(AgentTask)
            .where(AgentTask.tenant_id == _scope(), AgentTask.id == event.related_entity_id)
            .with_for_update(read=True)
        )
        if task is None or not task.is_active or task.job_type != "social.brief":
            return None
        try:
            schedule = schedule_for_task(task)
        except ValueError:
            return None
        if schedule.user_id != delivery.user_id or schedule.channel != delivery.channel:
            return None
        window = report_window_from_message(event, task=task, user_id=delivery.user_id)
        if window is None:
            return None
        from app.core.permissions import permission_scope
        from app.services.social.morning_brief import preview

        with permission_scope(user, member_grants=workspace_grants(role)):
            try:
                await preview(
                    _scope(),
                    delivery.user_id,
                    days=schedule.days,
                    now=datetime.now(UTC),
                    timezone_name=schedule.timezone,
                    report_start=window[0],
                    report_end=window[1],
                )
            except Exception:
                return None
        return SimpleNamespace(timezone=schedule.timezone)


historical_brief_notifications = HistoricalBriefNotifications()
