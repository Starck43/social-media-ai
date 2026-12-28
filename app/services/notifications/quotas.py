"""Settled usage notices. Never address a workspace transport or use the ambient actor."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select, text

from app.core.database import async_session_maker
from app.core.tenant_context import tenant_scope
from app.models import Notification, NotificationReceipt, Tenant, TenantUser
from app.models.notifications.notification import NotificationReplay
from app.types import NotificationType

logger = logging.getLogger(__name__)
_THRESHOLDS = (100, 95, 80)
_SEARCH = {
    "scanned": "просмотр публикаций",
    "requests": "запросы",
    "saved": "сохранение записей",
    "comments": "комментарии",
    "inputs": "материалы для анализа",
}


def threshold(used, limit):
    if type(limit) is not int or limit <= 0 or type(used) is not int:
        return None
    return next((n for n in _THRESHOLDS if used * 100 >= n * limit), None)


async def _publish(session, *, tenant_id, holder_id, metric, label, level, reset_at, task_id=None):
    reset = reset_at.astimezone(timezone.utc)
    if reset <= datetime.now(timezone.utc):
        return
    # A holder can consume one budget in multiple workspaces. The event index
    # alone only serializes a single origin. Keep the marker after receipt cleanup.
    await session.execute(text("SET LOCAL lock_timeout = '1s'"))
    await session.execute(select(func.pg_advisory_xact_lock(22171, holder_id)))
    prefix = f"quota:{holder_id}:{metric}:{reset.isoformat()}:"
    keys = [prefix + str(n) for n in _THRESHOLDS if n >= level]
    if await session.scalar(
        select(Notification.id).where(Notification.dedup_key.in_(keys)).limit(1)
    ) or await session.scalar(
        select(NotificationReplay.event_id).where(NotificationReplay.dedup_key.in_(keys)).limit(1)
    ):
        return
    action = (
        "Откройте задачу и уточните запрос или период."
        if task_id
        else "Проверьте расход и настройки модели в разделе «Тариф и лимиты»."
    )
    with tenant_scope(tenant_id):
        await NotificationReceipt.objects.publish(
            session=session,
            recipient_user_ids=[holder_id],
            title=f"{label} · достигнуто {level}%",
            message=f"Обновление лимита {reset:%d.%m.%Y %H:%M} UTC. {action}",
            severity="action_required" if level == 100 else "warning",
            notification_type=NotificationType.RATE_LIMIT_WARNING,
            related_entity_type="search_quota" if task_id else "managed_quota",
            related_entity_id=task_id or holder_id,
            dedup_key=prefix + str(level),
            expires_at=reset,
        )


async def managed_quota_alert(session, *, holder_id, used, limit, reset_at):
    """Called in a separate post-settlement transaction, with settled base units only."""
    level = threshold(used, limit)
    if level is None or reset_at.tzinfo is None:
        return
    tenant_id = await session.scalar(
        select(Tenant.id)
        .join(TenantUser, TenantUser.tenant_id == Tenant.id)
        .where(
            Tenant.plan_holder_user_id == holder_id,
            Tenant.is_active.is_(True),
            TenantUser.user_id == holder_id,
            TenantUser.channel == "web",
            TenantUser.is_active.is_(True),
            TenantUser.role_id.is_not(None),
        )
        .order_by(Tenant.id)
        .limit(1)
    )
    if tenant_id:
        await _publish(
            session,
            tenant_id=tenant_id,
            holder_id=holder_id,
            metric="credits",
            label="ИИ-кредиты за цикл",
            level=level,
            reset_at=reset_at,
        )


async def search_quota_alerts(batch):
    """Best effort after commit. Admission and ambiguous dispatches have no settled counts."""
    if batch is None or batch.settled is None:
        return
    try:
        budget, task_id = batch.budget, batch.row.task_id
        metrics = [
            (key, f"Дневной поиск · {_SEARCH[key]}", batch.settled["total"][key], limit)
            for key, limit in budget["plan_daily"].items()
            if batch.counts[key]
        ]
        if batch.counts["scanned"] and budget["task_daily"]:
            metrics.append(
                (
                    f"task-{task_id}",
                    f"Дневной просмотр по задаче №{task_id}",
                    batch.settled[str(task_id)]["scanned"],
                    budget["task_daily"],
                )
            )
        for metric, label, used, limit in metrics:
            if level := threshold(used, limit):
                async with async_session_maker() as session, session.begin():
                    await _publish(
                        session,
                        tenant_id=batch.row.tenant_id,
                        holder_id=budget["holder"],
                        metric=metric,
                        label=label,
                        level=level,
                        reset_at=datetime.fromisoformat(budget["reset"]),
                        task_id=task_id,
                    )
    except Exception:
        logger.warning("Search quota notification unavailable")
