"""Personal inbox projection and server-owned, reauthorized destinations."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from app.core.permissions import has_permission, permission_scope
from app.core.tenant_context import tenant_scope
from app.models import NotificationReceipt
from app.models.managers.tenant_manager import TenantUserManager
from app.models.notifications.notification import QUOTA_ENTITIES, outcome_run_id
from app.types import ActionType, NotificationType

from .attention import ENTITY_MODELS as WORKSPACE_ENTITY_MODELS
from .attention import positive_id, schedule_destinations, timestamp

ENTITY_MODELS = {**WORKSPACE_ENTITY_MODELS, "action": "botaction", "agentaction": "botaction", "botaction": "botaction"}
_TASK_TYPES = {"canonical_task", "task", "agenttask", "search_quota"}
_CONNECTIONS = "/web/settings?tab=connections"


def _valid_notification_id(value):
    return positive_id(value) and value <= 2_147_483_647


def _is_run_outcome(event):
    # Old run outcomes shared "task" with AgentTask. A malformed run key
    # must never fall through to a legacy lookup on the same numeric ID.
    return event.related_entity_type == "canonical_task" or (
        event.related_entity_type == "task" and (event.dedup_key or "").startswith("task-run:")
    )


@dataclass(frozen=True)
class InboxEntry:
    receipt: object
    event: object
    destination: str
    toast_status: str | None = None

    @property
    def category(self):
        entity, kind = self.event.related_entity_type, self.event.notification_type
        if kind == NotificationType.RATE_LIMIT_WARNING:
            return "limits"
        if kind in {NotificationType.SOURCE_AUTH_REQUIRED, NotificationType.CONNECTION_ERROR}:
            return "connections"
        if entity in {"planner_reminder", "commitment_reminder"}:
            return "reminders"
        if entity in {"document_approval", "action", "agentaction", "botaction"}:
            return "approvals" if self.event.severity == "action_required" else "results"
        if (
            kind in {NotificationType.API_ERROR, NotificationType.SOURCE_INACTIVE}
            or self.event.severity == "action_required"
        ):
            return "errors"
        if entity in {"digest", "digestrun", "social_morning_brief", "social_morning_brief_v2"}:
            return "digests"
        return "results"

    @property
    def group_key(self):
        event = self.event
        if not event.related_entity_type or not positive_id(event.related_entity_id):
            return None
        if event.related_entity_type in QUOTA_ENTITIES:
            # Keep different counters and cycles separate in the bell.
            return event.dedup_key.rsplit(":", 1)[0]
        entity = "canonical_task" if _is_run_outcome(event) else event.related_entity_type
        return (
            f"{event.tenant_id}:{entity}:{event.related_entity_id}:{event.notification_type.db_value}:{event.severity}"
        )


class PersonalInbox:
    def __init__(self, user):
        self.user = user
        self._memberships = None
        self._grants = {}
        self._connections = {}

    async def _oauth_destination(self, event):
        if (
            event.notification_type != NotificationType.SOURCE_AUTH_REQUIRED
            or not positive_id(event.related_entity_id)
            or not has_permission(self.user, "source", ActionType.CREATE)
        ):
            return None
        if event.tenant_id not in self._connections:
            self._connections[event.tenant_id] = await NotificationReceipt.objects.reauth_providers(self.user.id)
        provider = self._connections[event.tenant_id].get(event.id)
        if provider is None:
            return None
        if provider in {"bitrix24", "google_calendar", "slack"}:
            return f"{_CONNECTIONS}#conn-ws-{provider}"
        return _CONNECTIONS

    async def _origin_grants(self, tenant_id):
        manager = TenantUserManager()
        if self._memberships is None:
            self._memberships = await manager.web_memberships(self.user.id)
        membership = next((m for m in self._memberships if m.tenant_id == tenant_id), None)
        if membership is None or membership.role_id is None:
            return None
        if tenant_id not in self._grants:
            self._grants[tenant_id] = await manager.member_grants(membership)
        return self._grants[tenant_id]

    async def _task_destinations(self, events, *, toast_statuses=None):
        """Authorize the origin once per page, keeping runs and schedule IDs separate."""
        from sqlalchemy import select

        from app.core.access_catalog import workspace_grants
        from app.core.database import async_session_maker
        from app.models.planner import Task, TaskRun
        from app.services.planner.canonical_tasks import task_service

        by_origin = defaultdict(list)
        for event in events:
            if event.related_entity_type in _TASK_TYPES and positive_id(event.related_entity_id):
                by_origin[event.tenant_id].append(event)
        destinations = {}
        for tenant_id, batch in by_origin.items():
            grants = await self._origin_grants(tenant_id)
            if grants is None:
                continue
            with tenant_scope(tenant_id), permission_scope(self.user, member_grants=grants):
                async with async_session_maker() as session:
                    try:
                        identity = await task_service.action_actor(session, ActionType.VIEW, member_channel="web")
                    except PermissionError:
                        continue
                    _, actor_id, role = identity
                    can_read_agent = ("agenttask", ActionType.VIEW) in workspace_grants(role) and has_permission(
                        self.user, "agenttask", ActionType.VIEW
                    )
                    requested, schedules, quotas = {}, [], []
                    for event in batch:
                        if event.related_entity_type == "search_quota":
                            if event.notification_type == NotificationType.RATE_LIMIT_WARNING and (
                                event.dedup_key or ""
                            ).startswith(f"quota:{actor_id}:"):
                                quotas.append(event)
                        elif _is_run_outcome(event):
                            run_id = outcome_run_id(event.dedup_key)
                            if run_id:
                                requested[run_id] = event
                        elif can_read_agent and not (event.dedup_key or "").startswith("task-run:"):
                            schedules.append(event)
                    if quotas:
                        owned = select(Task.id).where(
                            Task.tenant_id == tenant_id,
                            Task.id.in_({event.related_entity_id for event in quotas}),
                            Task.owner_user_id == actor_id,
                            task_service.visibility(actor_id, role),
                        )
                        if not can_read_agent:
                            owned = owned.where(Task.recurrence_source.is_distinct_from("legacy_agent"))
                        task_ids = set(await session.scalars(owned))
                        for event in quotas:
                            if event.related_entity_id in task_ids:
                                destinations[event.id] = f"/web/tasks/{event.related_entity_id}"
                    if schedules:
                        links = await schedule_destinations(session, identity, {e.related_entity_id for e in schedules})
                        for event in schedules:
                            if event.related_entity_id in links:
                                destinations[event.id] = links[event.related_entity_id]
                    if not requested:
                        continue
                    query = (
                        select(TaskRun.id, TaskRun.task_id, TaskRun.status)
                        .join(Task, Task.id == TaskRun.task_id)
                        .where(
                            TaskRun.tenant_id == tenant_id,
                            TaskRun.id.in_(tuple(requested)),
                            Task.tenant_id == tenant_id,
                            task_service.visibility(actor_id, role),
                        )
                    )
                    if not can_read_agent:
                        query = query.where(Task.recurrence_source.is_distinct_from("legacy_agent"))
                    for run_id, task_id, status in await session.execute(query):
                        event = requested[run_id]
                        if task_id == event.related_entity_id:
                            destinations[event.id] = f"/web/tasks/{task_id}"
                            if toast_statuses is not None:
                                toast_statuses[event.id] = self._toast_status(event, status)
        return destinations

    async def destination(self, event):
        if event.related_entity_type in _TASK_TYPES:
            return (await self._task_destinations([event])).get(event.id)
        grants = await self._origin_grants(event.tenant_id)
        if grants is None:
            return None
        if event.related_entity_type == "managed_quota":
            if (
                event.notification_type == NotificationType.RATE_LIMIT_WARNING
                and event.related_entity_id == self.user.id
                and (event.dedup_key or "").startswith(f"quota:{self.user.id}:credits:")
            ):
                return "/web/settings?tab=tariff#account-tariff"
            return None
        if event.related_entity_type is None:
            return "/web/"
        if (
            event.related_entity_type == "platform"
            and event.related_entity_id is None
            and event.notification_type == NotificationType.RATE_LIMIT_WARNING
        ):
            return _CONNECTIONS
        if event.related_entity_type == "workspace_connection":
            with (
                tenant_scope(event.tenant_id),
                permission_scope(self.user, member_grants=grants),
            ):
                return await self._oauth_destination(event)
        if event.related_entity_type == "document_approval":
            # An inbox receipt alone is not document access: re-check current
            # workspace membership, source rights, ACL and boundary on open.
            if not positive_id(event.related_entity_id):
                return None
            from app.services.knowledge.documents import DocumentUnavailable, document_service

            try:
                with (
                    tenant_scope(event.tenant_id),
                    permission_scope(self.user, member_grants=grants),
                ):
                    document = await document_service.get(event.related_entity_id, boundary="local_only")
            except (DocumentUnavailable, PermissionError):
                return None
            return f"/documents/manage/{document.id}?boundary={document.data_boundary}"
        if event.related_entity_type == "planner_reminder":
            from .reminders import reminder_notifications

            with tenant_scope(event.tenant_id):
                return await reminder_notifications.destination(event, self.user.id)
        if event.related_entity_type == "commitment_reminder":
            from .reminders import reminder_notifications

            with (
                tenant_scope(event.tenant_id),
                permission_scope(self.user, member_grants=grants),
            ):
                return await reminder_notifications.commitment_destination(event, self.user.id)
        if event.related_entity_type in ("social_morning_brief", "social_morning_brief_v2"):
            from urllib.parse import urlencode

            from app.services.social.brief_history import delivered_window
            from app.services.social.brief_schedule import BRIEF_LINK
            from app.services.social.morning_brief import preview

            try:
                with (
                    tenant_scope(event.tenant_id),
                    permission_scope(self.user, member_grants=grants),
                ):
                    window = await delivered_window(event.tenant_id, self.user.id, notification_id=event.id)
                    await preview(
                        event.tenant_id,
                        self.user.id,
                        days=window.schedule.days,
                        timezone_name=window.schedule.timezone,
                        report_start=window.start,
                        report_end=window.end,
                    )
            except Exception:
                return None
            # Recheck the personal receipt on GET; do not put the signing token
            # from storage into an inbox-generated URL.
            return f"{BRIEF_LINK}?{urlencode({**window.query(), 'brief_id': event.id})}"
        # A receipt is personal and workspace membership was freshly checked.
        # Only this exact event kind gets a fixed, server-owned settings route.
        if (
            event.related_entity_type == "connection"
            and event.related_entity_id is None
            and event.notification_type == NotificationType.SOURCE_AUTH_REQUIRED
        ):
            return "/settings?tab=connections"
        model = ENTITY_MODELS.get(event.related_entity_type)
        if not model or not positive_id(event.related_entity_id) or (model, ActionType.VIEW) not in grants:
            return None
        from app.models import AgentAction, AgentScenario, AIAnalytics, DigestRun, Platform, Source

        cls, root = {
            "botaction": (AgentAction, "/actions"),
            "source": (Source, "/sources"),
            "aianalytics": (AIAnalytics, "/analytics"),
            "agentscenario": (AgentScenario, "/scenarios"),
            "digestrun": (DigestRun, "/digests"),
            "platform": (Platform, ""),
        }[model]
        if not root:
            return None
        with tenant_scope(event.tenant_id):
            target = await cls.objects.get(id=event.related_entity_id)
        if target is None or getattr(target, "tenant_id", event.tenant_id) != event.tenant_id:
            return None
        return root if model == "digestrun" else f"{root}/{target.id}"

    async def history(self, page, size=50):
        # Page on receipts before checking destinations. A revoked item must not
        # prevent access to later pages, nor shift the offset of the next page.
        rows = await NotificationReceipt.objects.list_for_user(self.user.id, limit=size + 1, offset=(page - 1) * size)
        return await self._project(rows[:size]), len(rows) > size

    async def entries(self, **filters):
        rows = await NotificationReceipt.objects.list_for_user(self.user.id, **filters)
        return await self._project(rows)

    async def _project(self, rows):
        # Cache only within one read. A subsequent acknowledgement must see revocations.
        self._memberships = None
        self._grants.clear()
        self._connections.clear()
        toast_statuses = {}
        tasks = await self._task_destinations((event for _, event in rows), toast_statuses=toast_statuses)
        entries = []
        for receipt, event in rows:
            destination = (
                tasks.get(event.id) if event.related_entity_type in _TASK_TYPES else await self.destination(event)
            )
            if destination is not None:
                entries.append(InboxEntry(receipt, event, destination, toast_statuses.get(event.id)))
        return entries

    async def read(self, notification_id):
        if not _valid_notification_id(notification_id):
            return False
        entries = await self.entries(notification_id=notification_id)
        if not entries:
            return False
        await NotificationReceipt.objects.mark_read(self.user.id, [notification_id])
        return True

    async def read_window(self, ids=None):
        if ids is not None and (not ids or len(ids) > 100 or any(not _valid_notification_id(value) for value in ids)):
            return 0
        entries = await self.entries(is_read=False, limit=100, notification_ids=ids)
        return (
            await NotificationReceipt.objects.mark_read(self.user.id, [e.event.id for e in entries]) if entries else 0
        )

    @staticmethod
    def _toast_status(event, status):
        # Called only with the current exact TaskRun from the scoped destination query.
        if not event.title or not event.title.strip():
            return None
        return {
            ("failed", NotificationType.API_ERROR, "action_required"): "error",
            ("unknown", NotificationType.REPORT_READY, "warning"): "warning",
            ("done", NotificationType.REPORT_READY, "warning"): "warning",
            ("done", NotificationType.REPORT_READY, "info"): "success",
            ("cancelled", NotificationType.REPORT_READY, "info"): "cancelled",
        }.get((status, event.notification_type, event.severity))

    async def snapshot(self, workspace_id, limit=30):
        entries = await self.entries(is_read=False, limit=100)
        limit = max(1, min(limit, 100))
        items = [
            dict(
                key=f"notification:user:{self.user.id}:{e.event.id}",
                kind="notification",
                scope="personal",
                user_id=self.user.id,
                workspace_id=e.event.tenant_id,
                title=e.event.title,
                message=e.event.message,
                severity=e.event.severity,
                toast_status=e.toast_status,
                category=e.category,
                group_key=e.group_key,
                state="unread",
                created_at=timestamp(e.event.created_at),
                destination=f"/notifications/open/{e.event.id}",
                action="read",
                id=e.event.id,
                read_id=e.event.id,
            )
            for e in entries
        ]
        errors = []
        connections = []
        try:
            from app.services.social.connections import statuses_needing_action

            for status in await statuses_needing_action(self.user.id):
                if (
                    status.platform not in {"vk", "telegram"}
                    or status.state not in {"reauth", "missing"}
                    or not status.needs_action
                    or not status.can_connect
                ):
                    continue
                connections.append(
                    dict(
                        key=f"connection:{workspace_id}:{self.user.id}:{status.platform}:{status.state}",
                        kind="connection",
                        platform=status.platform,
                        scope="personal",
                        workspace_id=workspace_id,
                        title={"vk": "ВКонтакте", "telegram": "Telegram"}[status.platform]
                        + ": проверьте личное подключение",
                        message="Ваше личное подключение. Изменить его можете только вы.",
                        state=status.state,
                        created_at="",
                        destination="/settings?tab=connections",
                        action="open",
                        read_id=None,
                    )
                )
        except Exception:
            errors.append("connections")
        deliveries = []
        try:
            from .delivery_signal import bell_item, personal_signals

            # Read-time aggregate (P8-T11): no receipt, nothing to mark read.
            deliveries = [bell_item(self.user.id, signal) for signal in await personal_signals(self.user)]
        except Exception:
            errors.append("deliveries")
        items = [*connections, *deliveries, *items]
        return dict(
            context={"workspace_id": workspace_id, "user_id": self.user.id},
            notifications=items[:limit],
            count=len(items[:limit]),
            has_more=len(items) > limit,
            complete=not errors,
            unavailable=errors,
            task_events_authorized=False,
            windowed=True,
        )
