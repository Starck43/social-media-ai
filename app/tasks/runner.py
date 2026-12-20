"""Poll canonical triggers and legacy schedules in the existing runtime loop."""

import asyncio
import logging
from datetime import datetime, timezone

from app.core.config import settings
from app.core.tenant_context import tenant_scope
from app.models.managers.agent_task_manager import AgentTaskManager

from .cron import resolve_tz

logger = logging.getLogger(__name__)

tasks = AgentTaskManager()


async def tick_tenant(
    tenant_id: int,
    now: datetime | None = None,
    tz: str | None = None,
    *,
    isolated_digest_subscription_id: int | None = None,
    protected_digest_subscription_id: int | None = None,
) -> dict:
    """One pass for a single workspace. Must be called inside its tenant scope.

    `tz` is the workspace's cron timezone; it must be the same one the task was
    scheduled with at creation, or the schedule shifts by the offset between the
    two zones on the first fire. Omit it only where no tenant row is at hand.

    The explicit digest ID is only for a separately prepared disposable
    custody rehearsal. Normal scheduler callers never discover or pass an ID.
    """
    now = now or datetime.now(timezone.utc)
    stats = {"due": 0, "enqueued": 0, "failed": 0}

    legacy_storage = True
    if settings.DB_SCHEMA == "t12_drill":
        from app.core.database import async_session_maker
        from app.tasks.maintenance import check_guards

        async with async_session_maker() as db:
            legacy_storage = await check_guards(db)
    due = await tasks.get_due(now) if legacy_storage else []
    stats["due"] = len(due)

    for task in due:
        receipt = await tasks._admit_task_run(
            task.id,
            now=now,
            scheduled=True,
            expected_next_run_at=task.next_run_at,
            timezone_name=tz or settings.SCHEDULER_TIMEZONE,
            **({"_scheduled_digest": True} if getattr(task, "job_type", None) == "digest.subscription" else {}),
        )
        if receipt is None or receipt["status"] == "busy":
            continue
        if receipt["status"] == "invalid_schedule":
            logger.error("scheduled_task_invalid_cron task_id=%s", task.id)
            stats["failed"] += 1
            continue
        stats["enqueued"] += 1
        logger.info("scheduled_task_enqueued task_id=%s job_id=%s", task.id, receipt["job"].id)

    if isolated_digest_subscription_id is not None:
        from app.services.digest.native_subscriptions import tick_isolated_subscription

        digest = await tick_isolated_subscription(tenant_id, isolated_digest_subscription_id, now=now)
        for key in stats:
            stats[key] += digest[key]

    if protected_digest_subscription_id is not None:
        from app.services.digest.protected_handoff import tick_subscription

        digest = await tick_subscription(tenant_id, protected_digest_subscription_id, now=now)
        for key in stats:
            stats[key] += digest[key]

    return stats


async def tick(*, protected_digest_target: tuple[int, int] | None = None) -> dict:
    """
    One task-runner pass across all workspaces.

    Returns stats: {"tenants": int, "due": int, "enqueued": int, "failed": int}

    A failing workspace is logged and skipped: one tenant's bad cron must not
    stop the others' digests.
    """
    from app.models import Tenant
    from app.services.task_run_triggers import task_trigger_service
    from app.tasks.maintenance import tick_maintenance

    # Tenant rows are global (not tenant-scoped), so this read needs no context.
    tenants = await Tenant.objects.filter(is_active=True)
    totals = {"tenants": len(tenants), "due": 0, "enqueued": 0, "failed": 0}

    for tenant in tenants:
        now = datetime.now(timezone.utc)
        with tenant_scope(tenant.id):
            # Each namespace has one cursor owner. Existing AgentTask schedules,
            # including system maintenance, remain on their original lane
            # until migration explicitly transfers ownership.
            for run_pass in (
                task_trigger_service.tick(tenant.id, now),
                tick_maintenance(tenant.id, now, resolve_tz(tenant)),
                tick_tenant(
                    tenant.id,
                    now=now,
                    tz=resolve_tz(tenant),
                    **(
                        {"protected_digest_subscription_id": protected_digest_target[1]}
                        if protected_digest_target is not None and protected_digest_target[0] == tenant.id
                        else {}
                    ),
                ),
            ):
                try:
                    stats = await run_pass
                except Exception:  # noqa: BLE001
                    logger.exception("Task tick failed for tenant id=%s", tenant.id)
                    continue
                for key in ("due", "enqueued", "failed"):
                    totals[key] += stats[key]

    return totals


async def run_forever(poll_seconds: int | None = None) -> None:
    """Continuously run ticks; each scheduled insertion/advance is atomically fenced."""
    poll = poll_seconds or settings.SCHEDULER_POLL_SECONDS
    logger.info(
        f"Task runner started (poll every {poll}s, default tz={settings.SCHEDULER_TIMEZONE}; "
        "a workspace with its own timezone uses that)"
    )
    while True:
        try:
            # Accounting repair shares the existing runtime scheduler owner.
            # It observes durable evidence only; it never retries provider HTTP.
            if getattr(settings, "LLM_DISPATCH_SEAM_ENABLED", False):
                from app.services.ai.settlement import LLMSettlementService

                try:
                    await LLMSettlementService().reconcile_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("llm_dispatch_reconcile_failed")
            stats = await tick()
            if stats["enqueued"] or stats["failed"]:
                logger.info(f"Task runner tick: {stats}")
        except asyncio.CancelledError:
            logger.info("Task runner stopped")
            break
        except Exception:
            logger.exception("Task runner tick failed")
        await asyncio.sleep(poll)
