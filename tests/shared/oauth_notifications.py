"""Notification and receipt statements used by the in-memory OAuth provider sessions."""

from app.models.notifications.notification import Notification


class OAuthNotificationSession:
    def __init__(self):
        self.notifications = []
        self.receipts = []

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

    def insert_notification(self, stmt):
        params = stmt.compile().params
        if stmt.table.name == "notifications":
            row = Notification(id=len(self.notifications) + 1, **params)
            self.add(row)
            return self.result([row])
        assert stmt.table.name == "notification_receipts"
        self.receipts.append((params["notification_id_m0"], params["user_id_m0"]))
        return self.result([])
