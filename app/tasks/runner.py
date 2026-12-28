"""Poll user task triggers and maintenance cursors."""

import asyncio
import logging
from datetime import datetime, timezone

from app.core.config import settings
from app.core.tenant_context import tenant_scope

from .cron import resolve_tz

logger = logging.getLogger(__name__)


async def tick() -> dict:
    """Poll both native owners once per active workspace, isolating failures."""
    from app.models import Tenant
    from app.services.digest.canonical_delivery import tick as tick_digests
    from app.services.task_run_triggers import task_trigger_service
    from app.tasks.maintenance import tick_maintenance

    # Tenant rows are global (not tenant-scoped), so this read needs no context.
    tenants = await Tenant.objects.filter(is_active=True)
    totals = {"tenants": len(tenants), "due": 0, "enqueued": 0, "failed": 0}

    for tenant in tenants:
        now = datetime.now(timezone.utc)
        with tenant_scope(tenant.id):
            for run_pass in (
                task_trigger_service.tick(tenant.id, now),
                tick_maintenance(tenant.id, now, resolve_tz(tenant)),
                tick_digests(now),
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
            from app.services.notifications.cleanup import tick_cleanup

            try:
                await tick_cleanup()
            except Exception:
                logger.warning("notification_cleanup_failed")
            stats = await tick()
            if stats["enqueued"] or stats["failed"]:
                logger.info(f"Task runner tick: {stats}")
        except asyncio.CancelledError:
            logger.info("Task runner stopped")
            break
        except Exception:
            logger.exception("Task runner tick failed")
        await asyncio.sleep(poll)
