"""Notification and receipt statements used by the in-memory OAuth provider sessions."""

from datetime import datetime, timezone

from app.models.notifications.notification import Notification, NotificationReplay
from app.types import NotificationType


class OAuthNotificationSession:
    def __init__(self):
        self.notifications = []
        self.receipts = []
        self.notification_replays = {}

    async def scalar(self, stmt):
        return (await self.execute(stmt)).scalar_one_or_none()

    async def scalars(self, stmt):
        params = stmt.compile().params
        assert params["channel_1"] == "web"
        return self.result(
            [
                uid
                for uid in params["id_1"]
                if uid in self.active_users and self.memberships.get((params["tenant_id_1"], uid), (False,))[0]
            ]
        )

    def resolve_reauth_notifications(self, stmt):
        """A new reauth incident resolves only the same connection's open incidents."""
        assert stmt.table.name == "notifications"
        params = stmt.compile().params
        assert params["related_entity_type_1"] == "workspace_connection"
        assert params["notification_type_1"] == NotificationType.SOURCE_AUTH_REQUIRED
        assert "resolved_at IS NULL" in str(stmt.whereclause)
        for row in self.notifications:
            if (
                row.tenant_id == params["tenant_id_1"]
                and row.related_entity_type == params["related_entity_type_1"]
                and row.related_entity_id == params["related_entity_id_1"]
                and row.notification_type == params["notification_type_1"]
                and row.resolved_at is None
            ):
                row.resolved_at = datetime.now(timezone.utc)
        return self.result([])

    def insert_notification(self, stmt):
        params = stmt.compile().params
        if stmt.table.name == "notifications":
            row = Notification(id=len(self.notifications) + 1, **params)
            self.add(row)
            return self.result([row])
        if stmt.table.name == "notification_replays":
            marker = NotificationReplay(**params)
            self.notification_replays.setdefault((marker.tenant_id, marker.dedup_key), marker)
            return self.result([])
        assert stmt.table.name == "notification_receipts"
        self.receipts.append((params["notification_id_m0"], params["user_id_m0"]))
        return self.result([])
