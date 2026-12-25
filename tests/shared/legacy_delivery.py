"""Historical schedule writers for quota, receipt and handoff rehearsals only."""

from datetime import datetime, timezone

from sqlalchemy import select

from app.models import DigestSubscription
from app.services.digest import subscriptions
from app.services.digest.subscriptions import JOB_TYPE, PRESETS, _tenant
from app.services.planner.canonical_tasks import task_service
from app.services.social.brief_schedule import (
    configure,
    next_occurrence,
    require_configuring_actor,
    schedule_for_task,
)
from app.services.task_execution_plans import _permits
from app.tasks.cron import next_run_at
from app.tasks.schedule_storage import delivery_paused
from app.types import ActionType
from tests.shared.legacy_brief_signing import signed_payload
from tests.shared.legacy_schedules import AgentTask
from tests.shared.legacy_task_creation import seed_legacy_mirror

UTC = timezone.utc


async def configure_subscription(session, task_id, period, *, timezone_name):
    """Exercise the pre-retirement writer and delegate stops to the live service."""
    if period == "no":
        return await subscriptions.configure(session, task_id, period, timezone_name=timezone_name)
    if delivery_paused(JOB_TYPE):
        raise PermissionError("scheduled_delivery_paused")
    identity = await task_service.action_actor(session, ActionType.UPDATE)
    task = await task_service._task(session, task_id, identity, lock=True)
    if period not in PRESETS:
        raise ValueError("invalid_digest_period")
    subscription = await session.scalar(
        select(DigestSubscription)
        .where(
            DigestSubscription.tenant_id == _tenant(),
            DigestSubscription.task_id == task.id,
        )
        .with_for_update()
    )
    if not _permits(identity, "digestrun", ActionType.CREATE):
        raise PermissionError("digest_create_denied")
    from app.services.digest import protected_handoff

    if subscription is not None and (
        subscription.native_epoch is not None or protected_handoff.expects_legacy_restore(subscription)
    ):
        # Pause remains safe; legacy settings must not rearm a staged alias.
        raise PermissionError("subscription_native_edit_unavailable")
    from app.services.tenancy.limits import require_schedule_capacity

    if subscription is None:
        await require_schedule_capacity(session, identity[0])
        schedule = AgentTask(
            tenant_id=identity[0],
            name=f"task-digest:{task.id}",
            job_type=JOB_TYPE,
            cron_expr=PRESETS[period],
            payload={},
            is_active=True,
        )
        session.add(schedule)
        await session.flush()
        subscription = DigestSubscription(
            tenant_id=identity[0],
            task_id=task.id,
            schedule_id=schedule.id,
            creator_id=identity[1],
            period=period,
            is_active=True,
        )
        session.add(subscription)
    else:
        schedule = await session.scalar(
            select(AgentTask)
            .where(
                AgentTask.tenant_id == identity[0],
                AgentTask.id == subscription.schedule_id,
            )
            .with_for_update()
        )
        if not schedule.is_active:
            await require_schedule_capacity(session, identity[0])
    from app.models import Tenant
    from app.tasks.cron import resolve_tz

    timezone_name = resolve_tz(await session.get(Tenant, identity[0]))
    changed = subscription.period != period or not subscription.is_active or schedule.next_run_at is None
    subscription.period = period
    subscription.creator_id = identity[1]
    subscription.is_active = schedule.is_active = True
    schedule.cron_expr = PRESETS[period]
    if changed:
        schedule.next_run_at = next_run_at(schedule.cron_expr, timezone_name, after=datetime.now(timezone.utc))
    await session.flush()
    return subscription


async def configure_schedule(
    tenant_id: int,
    user_id: int,
    *,
    local_time: str,
    timezone_name: str,
    days: int = 1,
    channel: str = "inbox",
    notify_confirmed: bool = False,
    now: datetime | None = None,
):
    """Create or update the recipient's single signed scheduled brief task.

    The task row is created inactive and signed in the same transaction after
    PostgreSQL assigns its ID. A conflicting or invalid task is never adopted.
    """
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from app.tasks.schedule_storage import delivery_paused
    from tests.shared.legacy_schedules import LegacySchedules

    if delivery_paused("social.brief"):
        raise PermissionError("scheduled_delivery_paused")

    from app.core.database import async_session_maker
    from app.core.tenant_context import current_tenant_id
    from app.models import MorningBriefSettings
    from app.models.managers.job_manager import JobManager
    from app.services.social import brief_writer
    from app.services.tenancy.limits import require_schedule_capacity
    from tests.shared.legacy_schedules import AgentTask

    schedule = configure(
        tenant_id,
        user_id,
        local_time=local_time,
        timezone_name=timezone_name,
        days=days,
        channel=channel,
        notify_confirmed=notify_confirmed,
    )
    require_configuring_actor(schedule)
    now = now or datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("brief_schedule_aware_time_required")
    if current_tenant_id() != tenant_id:
        raise PermissionError("social_brief_schedule_denied")
    task_name = f"Morning social brief [{user_id}]"
    next_at = next_occurrence(schedule, after=now)
    async with async_session_maker() as session:
        try:
            await JobManager.lock_source_admission(session, tenant_id)
            native_settings_id = await session.scalar(
                select(MorningBriefSettings.id).filter_by(tenant_id=tenant_id, user_id=user_id)
            )
            await brief_writer.configuration(session, tenant_id, user_id)
            if native_settings_id is not None:
                raise ValueError("brief_schedule_native_owner_present")
            named = await session.scalar(
                select(AgentTask).where(AgentTask.tenant_id == tenant_id, AgentTask.name == task_name).with_for_update()
            )
            task = None
            if named is not None:
                if named.job_type != "social.brief":
                    raise ValueError("brief_schedule_task_conflict")
                try:
                    existing = schedule_for_task(named)
                except ValueError:
                    raise ValueError("brief_schedule_task_conflict") from None
                if existing.user_id != user_id:
                    raise ValueError("brief_schedule_task_conflict")
                task = named
                if not task.is_active:
                    await require_schedule_capacity(session, tenant_id)
                await JobManager().delete_pending_for_task(session, tenant_id=tenant_id, task_id=task.id)
                task.cron_expr = schedule.cron_expr
                task.payload = signed_payload(schedule, task.id)
                task.is_active = True
                task.next_run_at = next_at
            else:
                # An existing signed schedule renamed by an editor is found by
                # task type and verified while locked; never create a second one.
                candidates = list(
                    (
                        await session.scalars(
                            select(AgentTask)
                            .where(AgentTask.tenant_id == tenant_id, AgentTask.job_type == "social.brief")
                            .order_by(AgentTask.id)
                            .with_for_update()
                        )
                    ).all()
                )
                matching = []
                for candidate in candidates:
                    try:
                        existing = schedule_for_task(candidate)
                    except ValueError:
                        continue
                    if existing.user_id == user_id:
                        matching.append(candidate)
                if matching:
                    if len(matching) != 1:
                        raise ValueError("brief_schedule_duplicate_tasks")
                    task = matching[0]
                    if not task.is_active:
                        await require_schedule_capacity(session, tenant_id)
                    await JobManager().delete_pending_for_task(session, tenant_id=tenant_id, task_id=task.id)
                    task.name = task_name
                    task.cron_expr = schedule.cron_expr
                    task.payload = signed_payload(schedule, task.id)
                    task.is_active = True
                    task.next_run_at = next_at
                else:
                    await require_schedule_capacity(session, tenant_id)
                    manager = LegacySchedules()
                    values = await manager._apply_tenant(
                        session,
                        {
                            "name": task_name,
                            "cron_expr": schedule.cron_expr,
                            "job_type": "social.brief",
                            "payload": {"kind": "social_morning_brief", "pending_setup": True},
                            "is_active": False,
                            "next_run_at": None,
                        },
                    )
                    await manager._validate_scenario_binding(session, tenant_id, None)
                    task = AgentTask(**values)
                    session.add(task)
                    await session.flush()
                    task.payload = signed_payload(schedule, task.id)
                    task.is_active = True
                    task.next_run_at = next_at
            await session.flush()
            await seed_legacy_mirror(session, task, owner_user_id=user_id)
            await session.commit()
            return task
        except IntegrityError:
            await session.rollback()
            raise ValueError("brief_schedule_task_conflict") from None
        except Exception:
            await session.rollback()
            raise
