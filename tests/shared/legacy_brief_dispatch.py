"""Historical signed brief producer for isolated admission, custody and reversal comparisons."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import Job, TenantUser, User, WorkspaceRole
from app.models.managers.job_manager import JobManager
from app.services.social import brief_schedule, brief_writer
from app.services.social.brief_schedule import (
    UTC,
    MorningBriefSchedule,
    schedule_for_task,
    verify_occurrence_token,
)
from tests.shared import legacy_brief_signing


def _aware_datetime(value):
    if not isinstance(value, str):
        raise ValueError("brief_scheduled_for_invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("brief_scheduled_for_invalid") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("brief_scheduled_for_invalid")
    return parsed


async def _recipient(tenant_id: int, user_id: int):
    async with async_session_maker() as session:
        user = await session.scalar(
            select(User).where(User.id == user_id, User.is_active.is_(True)).with_for_update(read=True)
        )
        membership = await session.scalar(
            select(TenantUser).where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.user_id == user_id,
                TenantUser.channel == "web",
                TenantUser.is_active.is_(True),
                TenantUser.role_id.is_not(None),
            )
        )
        role = None if membership is None else await session.get(WorkspaceRole, membership.role_id)
    if user is None or membership is None or role is None:
        return None
    from app.core.access_catalog import workspace_grants

    return user, role.codename, workspace_grants(role.codename)


async def handle_social_brief(payload, *, load_task):
    """Recheck current task signature and actor/source rights before publishing."""
    from app.tasks.schedule_storage import delivery_paused

    if delivery_paused("social.brief"):
        return {"status": "skipped", "reason": "scheduled_delivery_paused"}
    tenant_id = current_tenant_id()
    task_id = payload.get("agent_task_id") if isinstance(payload, dict) else None
    if type(task_id) is not int or task_id <= 0:
        task_id = None
    if is_bypass() or type(tenant_id) is not int or task_id is None:
        raise PermissionError("social_brief_workspace_required")
    task = await load_task(task_id)
    if task is None or task.tenant_id != tenant_id or not task.is_active:
        return {"status": "skipped", "reason": "schedule_unavailable"}
    schedule = schedule_for_task(task)
    current = task.payload if isinstance(task.payload, dict) else {}
    if payload.get("kind") != current.get("kind") or payload.get("signed_config") != current.get("signed_config"):
        return {"status": "skipped", "reason": "schedule_changed"}
    scheduled_for = _aware_datetime(payload.get("scheduled_for"))
    if not verify_occurrence_token(
        payload.get("occurrence_token"),
        tenant_id=tenant_id,
        task_id=task_id,
        config_token=current["signed_config"],
        scheduled_for=scheduled_for,
    ):
        return {"status": "skipped", "reason": "occurrence_invalid"}
    recipient = await _recipient(tenant_id, schedule.user_id)
    if recipient is None:
        return {"status": "skipped", "reason": "recipient_unavailable"}
    user, role, grants = recipient
    from app.core.permissions import permission_scope

    try:
        with permission_scope(user, is_owner=role == "owner", member_grants=grants):
            notification_id = await publish_dispatch(
                schedule,
                task_id=task_id,
                task_config_token=current["signed_config"],
                scheduled_for=scheduled_for,
            )
    except PermissionError:
        return {"status": "skipped", "reason": "actor_or_source_access_revoked"}
    if notification_id is None:
        return {"status": "skipped", "reason": "schedule_changed"}
    return {"status": "queued", "notification_id": notification_id}


async def execute_comparison_job(job):
    """Use the admitted v1 callback only for historical jobs, leaving the registry intact."""
    from app.jobs.dispatcher import _claimed_outcome, _execute_claimed, execute_job
    from app.jobs.handlers import _load_task

    if job.job_type != "social.brief":
        return await _execute_claimed(job)

    async def historical_handler(payload):
        return await handle_social_brief(payload, load_task=_load_task)

    return _claimed_outcome(await execute_job(job, historical_handler))


async def legacy_admission(db, task, *, scheduled_for, next_due, scheduled):
    from app.services.social import protected_brief_handoff as protected

    schedule = brief_writer._signed(task)
    selected = await brief_writer.get_writer(db, task.tenant_id, schedule.user_id, alias_id=task.id)
    if selected is None:
        return None
    if protected.bound(selected.definition_hash):
        try:
            # A busy row must unwind the failed statement before the scheduler
            # can leave this task held and proceed to other due tasks.
            async with db.begin_nested():
                _, row, _ = await brief_writer._pair(db, selected, writer="legacy")
                protected.require(scheduled and scheduled_for == selected.next_due_at)
                protected.require(brief_writer._next(schedule, scheduled_for) == next_due)
                if selected.claim_job_id is None:
                    # First legacy job after reversal: keep the exact scope of
                    # the proven two native windows until this job is claimed.
                    await _restored_boundary(db, task, row, schedule, selected)
                else:
                    previous = await brief_writer._job(db, selected.tenant_id, selected.claim_job_id, nowait=True)
                    event_id = await brief_writer._old_receipt(db, task, schedule, previous, scheduled_for, nowait=True)
                    await brief_writer._no_external(
                        db, selected.tenant_id, selected.user_id, [event_id], protected=True
                    )
        except PermissionError:
            raise protected.ProtectedBriefHeld(protected.HOLD) from None
        except DBAPIError as error:
            if not protected.busy(error):
                raise
            raise protected.ProtectedBriefHeld(protected.HOLD) from None
    else:
        await brief_writer._pair(db, selected, writer="legacy")
        brief_writer._require(
            scheduled
            and scheduled_for == selected.next_due_at
            and selected.claim_job_id is None
            and brief_writer._next(schedule, scheduled_for) == next_due,
            "brief_writer_legacy_claim_held",
        )
    return selected


async def _restored_boundary(db, task, row, schedule, selected, *, publishing=None):
    from app.services.social import protected_brief_handoff as protected

    due = brief_writer._next(schedule, brief_writer._next(schedule, selected.original_due_at))
    if publishing is None:
        brief_writer._require(due == selected.next_due_at, "brief_writer_native_cursor_changed")
    else:
        brief_writer._require(
            due <= publishing.run_at < brief_writer._next(schedule, due) == selected.next_due_at,
            "brief_writer_native_cursor_changed",
        )
    slots = await brief_writer._slots(db, selected.tenant_id, selected.user_id)
    brief_writer._require(
        protected.bound(selected.definition_hash)
        and selected.generation == 2
        and len(slots) == brief_writer._NATIVE_WINDOWS,
        "brief_writer_native_history_unproven",
    )
    _, events = await brief_writer._window_receipts(db, selected, row, schedule, slots, publishing=None, nowait=True)
    await brief_writer._no_external(db, row.tenant_id, row.user_id, events, protected=True)
    jobs = [publishing.id] if publishing is not None else []
    if selected.legacy_predecessor_job_id is not None:
        previous = await brief_writer._job(db, selected.tenant_id, selected.legacy_predecessor_job_id, nowait=True)
        jobs.append(previous.id)
        events.append(
            await brief_writer._old_receipt(db, task, schedule, previous, selected.original_due_at, nowait=True)
        )
    await brief_writer._protected_history(db, task, schedule, jobs, events)


async def legacy_publication(db, task, schedule, scheduled_for, selected):
    from app.services.social import protected_brief_handoff as protected

    if selected is None:
        return
    _, row, _ = await brief_writer._pair(db, selected, writer="legacy")
    claim = brief_writer._require_claim(selected, selected.claim_job_id)
    brief_writer._require(
        claim.job_type == brief_writer._LEGACY_JOB
        and claim.agent_task_id == task.id
        and claim.initiated_by_user_id is None
        and brief_writer._next(schedule, scheduled_for) == selected.next_due_at,
        "brief_writer_stale_generation",
    )
    job = await db.scalar(
        select(Job)
        .filter_by(status="running", task_run_id=None)
        .where(*JobManager._claim_predicates(Job, claim))
        .with_for_update(read=True)
    )
    brief_writer._require(
        job is not None
        and isinstance(job.payload, dict)
        and job.payload.get("scheduled_for") == scheduled_for.astimezone(brief_schedule.UTC).isoformat()
        and job.payload.get("signed_config") == task.payload["signed_config"]
        and brief_schedule.verify_occurrence_token(
            job.payload.get("occurrence_token"),
            tenant_id=task.tenant_id,
            task_id=task.id,
            config_token=task.payload["signed_config"],
            scheduled_for=scheduled_for,
        ),
        "brief_writer_stale_generation",
    )
    if protected.bound(selected.definition_hash):
        next_to_restore = brief_writer._next(schedule, brief_writer._next(schedule, selected.original_due_at))
        if scheduled_for == next_to_restore:
            await _restored_boundary(db, task, row, schedule, selected, publishing=job)
        else:
            protected.require(scheduled_for > next_to_restore)
        # Preserve the original signed v1 payload; no native ID can publish
        # through either the legacy claim or the retained prior-window chain.
    brief_writer._require(
        (
            await brief_schedule.delivery_window(
                db, schedule.user_id, schedule.timezone, now=datetime.now(brief_schedule.UTC)
            )
        )[0]
        is None,
        "brief_writer_preferences_hold",
    )


async def publish_dispatch(
    schedule: MorningBriefSchedule,
    *,
    task_id: int,
    task_config_token: str,
    scheduled_for: datetime,
) -> int | None:
    """Commit the event and delivery together, or skip a superseded preview."""
    from sqlalchemy.dialects.postgresql import insert

    from app.core.database import async_session_maker
    from app.models import NotificationDelivery, NotificationReceipt
    from app.tasks.schedule_storage import delivery_paused
    from app.types import NotificationType
    from tests.shared.legacy_schedules import AgentTask

    if delivery_paused("social.brief"):
        return None
    prepared = await legacy_brief_signing.prepare_dispatch(
        schedule,
        task_id=task_id,
        task_config_token=task_config_token,
        scheduled_for=scheduled_for,
    )
    instant = datetime.now(UTC)
    async with async_session_maker() as session:
        # Preview can overlap a schedule edit. Serialize the final check with
        # configuration until the per-recipient window reservation commits.
        await JobManager.lock_source_admission(session, schedule.tenant_id)
        selected = await brief_writer.get_writer(session, schedule.tenant_id, schedule.user_id, alias_id=task_id)
        task = await session.scalar(
            select(AgentTask)
            .where(
                AgentTask.tenant_id == schedule.tenant_id,
                AgentTask.id == task_id,
                AgentTask.is_active.is_(True),
                AgentTask.job_type == "social.brief",
            )
            .with_for_update(read=True)
        )
        if task is None or schedule_for_task(task) != schedule or task.payload["signed_config"] != task_config_token:
            return None
        await legacy_publication(session, task, schedule, scheduled_for, selected)
        event = await NotificationReceipt.objects.publish(
            session=session,
            recipient_user_ids=[schedule.user_id],
            title=prepared["title"],
            message=(
                (
                    "Внешняя отправка этого обзора недоступна; откройте его во входящих. "
                    if schedule.channel == "max"
                    else (
                        "Для внешней отправки не настроена ссылка; откройте обзор во входящих. "
                        if schedule.channel == "telegram" and not prepared["external_link_available"]
                        else ""
                    )
                )
                + prepared["message"]
            ),
            notification_type=NotificationType.SYSTEM_UPDATE,
            related_entity_type="social_morning_brief",
            related_entity_id=task_id,
            severity=(
                "warning"
                if schedule.channel == "max"
                or (schedule.channel == "telegram" and not prepared["external_link_available"])
                else "info"
            ),
            dedup_key=prepared["dedup_key"],
            expires_at=instant + timedelta(days=30),
        )
        if schedule.channel != "inbox":
            delivered_channel = "max" if schedule.channel == "max" else "telegram"
            blocked = schedule.channel == "max" or (
                schedule.channel == "telegram" and not prepared["external_link_available"]
            )
            statement = insert(NotificationDelivery).values(
                tenant_id=schedule.tenant_id,
                notification_id=event.id,
                user_id=schedule.user_id,
                channel=delivered_channel,
                state="blocked" if blocked else "pending",
                next_attempt_at=instant,
                error_code=(
                    "channel_not_implemented"
                    if schedule.channel == "max"
                    else "public_base_url_unavailable" if blocked and schedule.channel == "telegram" else None
                ),
            )
            await session.execute(
                statement.on_conflict_do_nothing(
                    index_elements=[
                        NotificationDelivery.notification_id,
                        NotificationDelivery.user_id,
                        NotificationDelivery.channel,
                    ]
                )
            )
        await session.commit()
        return event.id
