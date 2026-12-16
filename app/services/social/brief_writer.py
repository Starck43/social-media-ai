"""One reversible writer for a signed personal Inbox schedule; no discovery."""

from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import or_, select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.jobs.progress import current_claim
from app.models import (
    ActionAuditEvent,
    AgentTask,
    Job,
    MorningBriefOccurrence,
    MorningBriefSettings,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
    User,
)
from app.models.managers.job_manager import JobManager
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.social import brief_schedule as legacy
from app.services.social.brief_history import _message_token
from app.services.social.morning_brief import local_window, require_actor
from app.services.social.native_brief_intent import NATIVE_EVENT, NativeIntent, next_local_due, verify_intent
from app.types import NotificationType

_LEGACY_JOB = "social.brief"
_NATIVE_JOB = "social.brief.native"
_LEGACY_EVENT = "social_morning_brief"
_NATIVE_WINDOWS = 2


def _require(value, code):
    if not value:
        raise PermissionError(code)


def _enabled():
    _require(
        settings.DB_SCHEMA == "t12_drill"
        and settings.BRIEF_WRITER_SELECTOR_ENABLED
        and not settings.USER_SERVICE_PLANS_ENABLED,
        "brief_writer_fixture_disabled",
    )


async def _private(db):
    _enabled()
    _require(
        await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")),
        "brief_writer_private_socket_required",
    )


def _next(schedule, after):
    old, new = legacy.next_occurrence(schedule, after=after), next_local_due(schedule, after)
    _require(old == new, "brief_writer_cadence_disagreement")
    return old


def _hash(task):
    return sha256(task.payload["signed_config"].encode()).hexdigest()


def _signed(task):
    try:
        return legacy.schedule_for_task(task)
    except ValueError:
        raise PermissionError("brief_writer_alias_unproven") from None


async def get_writer(db, tenant_id, user_id, *, alias_id=None, settings_id=None, nowait=False):
    """Call only with the established workspace admission lock held."""
    keys = [MorningBriefWriter.user_id == user_id]
    if alias_id is not None:
        keys.append(MorningBriefWriter.alias_id == alias_id)
    if settings_id is not None:
        keys.append(MorningBriefWriter.settings_id == settings_id)
    matches = list(
        await db.scalars(
            select(MorningBriefWriter)
            .filter_by(tenant_id=tenant_id)
            .where(or_(*keys))
            .limit(2)
            .with_for_update(nowait=nowait)
        )
    )
    _require(len(matches) <= 1 and (not matches or matches[0].user_id == user_id), "brief_writer_identity_changed")
    return matches[0] if matches else None


async def protected_for_recipient(db, tenant_id, user_id, *, active_native_only=False):
    from app.services.social.protected_brief_handoff import bound

    query = select(MorningBriefWriter.definition_hash).filter_by(tenant_id=tenant_id, user_id=user_id)
    if active_native_only:
        query = query.filter_by(writer="native", generation=1)
    return bound(await db.scalar(query))


def _plain_alias(task):
    return (
        task.trigger_config == {}
        and task.trigger_type is None
        and task.action_type is None
        and task.agent_scenario_id is None
        and task.rate_limit_per_hour is None
        and task.cooldown_seconds is None
        and task.launch_key is None
        and task.launch_job_id is None
        and task.launch_fingerprint is None
        and not task.dry_run
    )


async def _pair(db, selected, *, writer):
    from app.services.social import protected_brief_handoff as protected
    from app.services.social.native_morning_brief import _definition, _recipient

    is_protected = protected.bound(selected.definition_hash)
    aliases = list(
        await db.scalars(
            select(AgentTask)
            .filter_by(tenant_id=selected.tenant_id, job_type=_LEGACY_JOB)
            .limit(2)
            .with_for_update(read=True, nowait=is_protected)
        )
    )
    _require(len(aliases) == 1 and aliases[0].id == selected.alias_id, "brief_writer_alias_unproven")
    task = aliases[0]
    schedule = _signed(task)
    row = await db.scalar(
        select(MorningBriefSettings)
        .filter_by(id=selected.settings_id, tenant_id=selected.tenant_id, user_id=selected.user_id)
        .with_for_update(nowait=is_protected)
    )
    _require(
        row is not None
        and row.revision == selected.settings_revision
        and (row.local_time, row.timezone_name, row.days) == (schedule.local_time, schedule.timezone, schedule.days)
        and (
            (
                writer == "native"
                and row.enabled
                and row.inbox_consent
                and row.next_due_at == selected.next_due_at
                and _definition(row) == schedule
                and not task.is_active
                and task.next_run_at is None
            )
            or (
                writer == "legacy"
                and task.is_active
                and task.next_run_at == selected.next_due_at
                and not row.enabled
                and not row.inbox_consent
                and row.next_due_at is None
            )
        ),
        "brief_writer_pair_changed",
    )
    _require(_selection_matches(selected, writer, schedule), "brief_writer_scope_held")
    _require(_plain_alias(task), "brief_writer_alias_unproven")
    if is_protected:
        protected.require(selected.generation == (1 if writer == "native" else 2))
        proof = await protected.authority(db, task, schedule)
        protected.require(protected.valid_definition(task, selected, proof))
        await _require_alias_writer(db, task)
    else:
        _require(_hash(task) == selected.definition_hash, "brief_writer_pair_changed")
        await _private(db)
        user = await db.scalar(select(User).filter_by(id=schedule.user_id, is_active=True).with_for_update(read=True))
        await _recipient(db, schedule, user)
    return task, row, schedule


def _selection_matches(selected, writer, schedule):
    return (
        selected.writer == writer
        and (selected.tenant_id, selected.user_id) == (schedule.tenant_id, schedule.user_id)
        and schedule.channel == "inbox"
        and schedule.notify_confirmed is True
    )


async def _require_alias_writer(db, task):
    from app.services.planner.legacy_migration import LegacyMappingConflict, compatibility_writer

    try:
        await compatibility_writer.require_agent_writer(db, task)
    except LegacyMappingConflict:
        raise PermissionError("brief_writer_alias_unproven") from None


async def legacy_admission(db, task, *, scheduled_for, next_due, scheduled):
    from app.services.social import protected_brief_handoff as protected

    schedule = _signed(task)
    selected = await get_writer(db, task.tenant_id, schedule.user_id, alias_id=task.id)
    if selected is None:
        return None
    if protected.bound(selected.definition_hash):
        try:
            # A busy row must unwind the failed statement before the scheduler
            # can leave this task held and proceed to other due tasks.
            async with db.begin_nested():
                _, row, _ = await _pair(db, selected, writer="legacy")
                protected.require(scheduled and scheduled_for == selected.next_due_at)
                protected.require(_next(schedule, scheduled_for) == next_due)
                if selected.claim_job_id is None:
                    # First legacy job after reversal: keep the exact scope of
                    # the proven two native windows until this job is claimed.
                    await _restored_boundary(db, task, row, schedule, selected)
                else:
                    previous = await _job(db, selected.tenant_id, selected.claim_job_id, nowait=True)
                    event_id = await _old_receipt(db, task, schedule, previous, scheduled_for, nowait=True)
                    await _no_external(db, selected.tenant_id, selected.user_id, [event_id], protected=True)
        except PermissionError:
            raise protected.ProtectedBriefHeld(protected.HOLD) from None
        except DBAPIError as error:
            if not protected.busy(error):
                raise
            raise protected.ProtectedBriefHeld(protected.HOLD) from None
    else:
        await _pair(db, selected, writer="legacy")
        _require(
            scheduled
            and scheduled_for == selected.next_due_at
            and selected.claim_job_id is None
            and _next(schedule, scheduled_for) == next_due,
            "brief_writer_legacy_claim_held",
        )
    return selected


async def native_admission(db, row, *, now, protected_tick=False):
    from app.services.social import protected_brief_handoff as protected

    selected = await get_writer(db, row.tenant_id, row.user_id, settings_id=row.id)
    is_protected = selected is not None and protected.bound(selected.definition_hash)
    protected.require(is_protected == protected_tick)
    if selected is None:
        return None
    task, _, schedule = await _pair(db, selected, writer="native")
    slots = await _slots(db, row.tenant_id, row.user_id)
    _require(len(slots) < _NATIVE_WINDOWS, "brief_writer_native_claim_held")
    _require(_next(schedule, row.next_due_at) == _next(schedule, now), "brief_writer_cadence_disagreement")
    await _verify_native_history(db, task, selected, row, schedule, slots)
    return selected


def record_admission(selected, job, next_due):
    if selected is not None:
        selected.claim_job_id, selected.claim_generation = job.id, selected.generation
        selected.next_due_at = next_due


def _require_claim(selected, job_id):
    claim = current_claim()
    _require(
        claim is not None
        and claim.tenant_id == selected.tenant_id
        and claim.job_id == job_id
        and selected.claim_job_id == job_id
        and selected.claim_generation == selected.generation
        # Only generation one may own native jobs. There is no re-enrollment.
        and (claim.job_type != _NATIVE_JOB or selected.generation == 1),
        "brief_writer_stale_generation",
    )
    return claim


async def legacy_publication(db, task, schedule, scheduled_for, selected):
    from app.services.social import protected_brief_handoff as protected

    if selected is None:
        return
    _, row, _ = await _pair(db, selected, writer="legacy")
    claim = _require_claim(selected, selected.claim_job_id)
    _require(
        claim.job_type == _LEGACY_JOB
        and claim.agent_task_id == task.id
        and claim.initiated_by_user_id is None
        and _next(schedule, scheduled_for) == selected.next_due_at,
        "brief_writer_stale_generation",
    )
    job = await db.scalar(
        select(Job)
        .filter_by(status="running", task_run_id=None)
        .where(*JobManager._claim_predicates(Job, claim))
        .with_for_update(read=True)
    )
    _require(
        job is not None
        and isinstance(job.payload, dict)
        and job.payload.get("scheduled_for") == scheduled_for.astimezone(legacy.UTC).isoformat()
        and job.payload.get("signed_config") == task.payload["signed_config"]
        and legacy.verify_occurrence_token(
            job.payload.get("occurrence_token"),
            tenant_id=task.tenant_id,
            task_id=task.id,
            config_token=task.payload["signed_config"],
            scheduled_for=scheduled_for,
        ),
        "brief_writer_stale_generation",
    )
    if protected.bound(selected.definition_hash):
        next_to_restore = _next(schedule, _next(schedule, selected.original_due_at))
        if scheduled_for == next_to_restore:
            await _restored_boundary(db, task, row, schedule, selected, publishing=job)
        else:
            protected.require(scheduled_for > next_to_restore)
        # Preserve the original signed v1 payload; no native ID can publish
        # through either the legacy claim or the retained prior-window chain.
    _require(
        (await legacy.delivery_window(db, schedule.user_id, schedule.timezone, now=datetime.now(legacy.UTC)))[0]
        is None,
        "brief_writer_preferences_hold",
    )


async def native_publication(db, row, slot, job):
    selected = await get_writer(db, row.tenant_id, row.user_id, settings_id=row.id)
    if selected is None:
        return None
    task, _, schedule = await _pair(db, selected, writer="native")
    _require_claim(selected, job.id)
    slots = await _slots(db, row.tenant_id, row.user_id)
    _require(slots and slots[-1].id == slot.id, "brief_writer_stale_generation")
    await _verify_native_history(db, task, selected, row, schedule, slots, publishing=job)
    return selected


async def configuration(db, tenant_id, user_id, *, revoke_native=False, requested=None):
    selected = await get_writer(db, tenant_id, user_id)
    if selected is None:
        return
    _require(revoke_native and selected.writer == "native", "brief_writer_configuration_held")
    # Preserve ancestry while revoking producer authority; no rearm from HOLD.
    _, _, signed = await _pair(db, selected, writer="native")
    _require(
        requested is not None
        and (requested.local_time, requested.timezone, requested.days)
        == (signed.local_time, signed.timezone, signed.days),
        "brief_writer_configuration_held",
    )
    _hold_native(selected)


def _hold_native(selected):
    selected.writer = "hold"
    selected.generation += 1
    selected.next_due_at = selected.claim_job_id = selected.claim_generation = None


async def _receipt(db, schedule, job, origin, due, *, nowait=False):
    _require(
        job is not None
        and job.status == "done"
        and job.tenant_id == schedule.tenant_id
        and job.initiated_by_user_id is None
        and job.task_run_id is None
        and isinstance(job.result, dict)
        and job.result.get("status") == "queued"
        and type(job.result.get("notification_id")) is int,
        "brief_writer_receipt_unsettled",
    )
    notification_id = job.result["notification_id"]
    event = await db.scalar(
        select(Notification)
        .filter_by(
            tenant_id=schedule.tenant_id,
            id=notification_id,
            related_entity_type=origin[0],
            related_entity_id=origin[1],
            notification_type=NotificationType.SYSTEM_UPDATE,
        )
        .with_for_update(read=True, nowait=nowait)
    )
    rows = list(
        await db.scalars(
            select(NotificationReceipt)
            .filter_by(notification_id=notification_id)
            .limit(2)
            .with_for_update(read=True, nowait=nowait)
        )
    )
    start, end = local_window(due, schedule.timezone, schedule.days)
    now = datetime.now(legacy.UTC)
    _require(
        event is not None
        and event.expires_at is not None
        and event.expires_at > now
        and event.dedup_key == legacy.idempotency_key(schedule, start=start, end=end)
        and len(rows) == 1
        and rows[0].user_id == schedule.user_id
        and rows[0].dismissed_at is None
        and (rows[0].snoozed_until is None or rows[0].snoozed_until <= now),
        "brief_writer_receipt_unproven",
    )
    return event


async def _old_receipt(db, task, schedule, job, through, *, nowait=False):
    signed_config = task.payload["signed_config"]
    _require(isinstance(job.payload, dict), "brief_writer_old_authority_unproven")
    try:
        due = datetime.fromisoformat(job.payload["scheduled_for"])
    except (KeyError, TypeError, ValueError):
        raise PermissionError("brief_writer_old_authority_unproven") from None
    _require(
        due.utcoffset() is not None
        and job.agent_task_id == task.id
        and job.job_type == _LEGACY_JOB
        and job.payload.get("signed_config") == signed_config
        and legacy.verify_occurrence_token(
            job.payload.get("occurrence_token"),
            tenant_id=task.tenant_id,
            task_id=task.id,
            config_token=signed_config,
            scheduled_for=due,
        )
        and _next(schedule, due - timedelta(microseconds=1)) == due
        and due <= job.run_at < through
        and _next(schedule, due) == _next(schedule, job.run_at) == through,
        "brief_writer_old_authority_unproven",
    )
    audits = list(
        await db.scalars(
            select(ActionAuditEvent.id)
            .filter_by(
                tenant_id=task.tenant_id,
                job_id=job.id,
                action="scheduling.task_admit",
                actor_kind="scheduler",
                resource_kind="agent_task",
                resource_id=str(task.id),
                outcome="succeeded",
            )
            .limit(2)
        )
    )
    event = await _receipt(db, schedule, job, (_LEGACY_EVENT, task.id), due, nowait=nowait)
    _require(
        len(audits) == 1
        and legacy.report_window_from_message(event, task=task, user_id=schedule.user_id)
        == local_window(due, schedule.timezone, schedule.days),
        "brief_writer_old_authority_unproven",
    )
    return event.id


async def _slots(db, tenant_id, user_id):
    return list(
        await db.scalars(
            select(MorningBriefOccurrence)
            .filter_by(tenant_id=tenant_id, user_id=user_id)
            .order_by(MorningBriefOccurrence.due_at)
            .limit(_NATIVE_WINDOWS + 1)
            .with_for_update()
        )
    )


async def _native_history(db, selected, row, schedule, slots, *, publishing=None, restored=False):
    from app.services.social import protected_brief_handoff as protected

    is_protected = protected.bound(selected.definition_hash)
    """Prove a contiguous prefix, including every earlier receipt, before replacing the latest claim."""
    _require(
        (
            (
                restored
                and is_protected
                and not publishing
                and selected.generation == 2
                and len(slots) == _NATIVE_WINDOWS
            )
            or (
                not restored
                and selected.generation == 1
                and len(slots) <= _NATIVE_WINDOWS
                and selected.claim_job_id == (slots[-1].job_id if slots else None)
                and selected.claim_generation == (selected.generation if slots else None)
            )
        ),
        "brief_writer_native_history_unproven",
    )
    due = selected.original_due_at
    events = []
    for slot in slots:
        _require(slot.due_at == due, "brief_writer_native_history_unproven")
        due = _next(schedule, due)
        if publishing is not None and slot.job_id == publishing.id:
            # The handler has already locked and verified this signed slot and its running Job.
            _require(slot.due_at <= publishing.run_at < due, "brief_writer_native_history_unproven")
            continue
        job = await _job(db, row.tenant_id, slot.job_id, nowait=is_protected)
        events.append(await _new_receipt(db, row, schedule, slot, job, due, nowait=is_protected))
    if not restored:
        _require(due == selected.next_due_at, "brief_writer_native_history_unproven")
    await _no_external(db, row.tenant_id, row.user_id, events, protected=is_protected)
    return events


async def _verify_native_history(db, task, selected, row, schedule, slots, *, publishing=None):
    from app.services.social.protected_brief_handoff import bound

    events = await _native_history(db, selected, row, schedule, slots, publishing=publishing)
    if not bound(selected.definition_hash):
        return
    legacy_ids = []
    if selected.legacy_predecessor_job_id is not None:
        previous = await _job(db, selected.tenant_id, selected.legacy_predecessor_job_id, nowait=True)
        legacy_ids.append(previous.id)
        events.append(await _old_receipt(db, task, schedule, previous, selected.original_due_at, nowait=True))
    await _protected_history(db, task, schedule, legacy_ids, events)


async def _new_receipt(db, row, schedule, slot, job, observed_due, *, nowait=False):
    _require(
        job is not None
        and job.job_type == _NATIVE_JOB
        and job.agent_task_id is None
        and (slot.settings_id, slot.settings_revision, slot.job_id) == (row.id, row.revision, job.id)
        and slot.due_at <= job.run_at < observed_due
        and _next(schedule, slot.due_at) == _next(schedule, job.run_at) == observed_due,
        "brief_writer_native_history_unproven",
    )
    event = await _receipt(db, schedule, job, (NATIVE_EVENT, slot.id), slot.due_at, nowait=nowait)
    signed = verify_intent(slot.intent_token, tenant_id=row.tenant_id, user_id=row.user_id)
    _require(
        event.id == slot.notification_id
        and _message_token(event) == slot.intent_token
        and signed == NativeIntent(row.id, row.revision, slot.id, schedule, slot.due_at)
        and signed.window[1] == slot.local_date,
        "brief_writer_native_history_unproven",
    )
    return event.id


async def _drained(db, tenant_id, user_id, allowed_jobs, allowed_events):
    # Low-level enqueue is not a writer API. Fence it only in this disposable
    # switch transaction, never during normal admission, preview or publication.
    await db.execute(text('LOCK TABLE "t12_drill"."jobs" IN SHARE ROW EXCLUSIVE MODE NOWAIT'))
    jobs = list(
        await db.scalars(
            select(Job.id)
            .where(
                Job.tenant_id == tenant_id,
                (Job.status.in_(("pending", "running"))) | Job.job_type.in_((_LEGACY_JOB, _NATIVE_JOB)),
            )
            .limit(4)
        )
    )
    _require(set(jobs) == set(allowed_jobs), "brief_writer_drain_required")
    events = list(
        await db.scalars(
            select(Notification.id)
            .where(
                Notification.tenant_id == tenant_id, Notification.related_entity_type.in_((_LEGACY_EVENT, NATIVE_EVENT))
            )
            .limit(4)
        )
    )
    _require(set(events) == set(allowed_events), "brief_writer_history_unbound")
    await _no_external(db, tenant_id, user_id, allowed_events)


async def _no_external(db, tenant_id, user_id, allowed_events, *, protected=False):
    matching = NotificationDelivery.notification_id.in_(allowed_events)
    if not protected:
        matching = (NotificationDelivery.user_id == user_id) | matching
    external = await db.scalar(
        select(NotificationDelivery.id).where(NotificationDelivery.tenant_id == tenant_id, matching).limit(1)
    )
    _require(external is None, "brief_writer_external_history")


async def _job(db, tenant, job_id, *, nowait=False):
    job = await db.scalar(select(Job).filter_by(tenant_id=tenant, id=job_id).with_for_update(read=True, nowait=nowait))
    _require(job is not None, "brief_writer_old_authority_unproven")
    return job


async def _enrollment_alias(db, tenant, user_id, expected_due, *, protected=False):
    aliases = list(
        await db.scalars(
            select(AgentTask)
            .filter_by(tenant_id=tenant, job_type=_LEGACY_JOB)
            .limit(2)
            .with_for_update(nowait=protected)
        )
    )
    _require(len(aliases) == 1, "brief_writer_alias_unproven")
    task = aliases[0]
    schedule = _signed(task)
    _require(
        schedule.user_id == user_id
        and schedule.channel == "inbox"
        and schedule.notify_confirmed
        and task.is_active
        and not task.last_error
        and _plain_alias(task)
        and task.next_run_at == expected_due,
        "brief_writer_alias_unproven",
    )
    if protected:
        await _require_alias_writer(db, task)
    _require(
        await db.scalar(select(MorningBriefSettings.id).filter_by(tenant_id=tenant, user_id=user_id)) is None,
        "brief_writer_existing_settings",
    )
    predecessors = list(
        await db.scalars(
            select(Job)
            .filter_by(tenant_id=tenant, agent_task_id=task.id)
            .limit(2)
            .with_for_update(read=True, nowait=protected)
        )
    )
    _require(len(predecessors) <= 1, "brief_writer_old_authority_unproven")
    previous = predecessors[0] if predecessors else None
    _require(previous is not None or task.last_run_at is None, "brief_writer_old_authority_unproven")
    return task, schedule, previous


async def _enroll(db, task, schedule, previous, expected_due, *, proof=None):
    row = MorningBriefSettings(
        tenant_id=task.tenant_id,
        user_id=schedule.user_id,
        revision=1,
        enabled=True,
        inbox_consent=True,
        local_time=schedule.local_time,
        timezone_name=schedule.timezone,
        days=schedule.days,
        next_due_at=expected_due,
    )
    db.add(row)
    await db.flush()
    selected = MorningBriefWriter(
        tenant_id=task.tenant_id,
        user_id=schedule.user_id,
        alias_id=task.id,
        settings_id=row.id,
        settings_revision=row.revision,
        definition_hash=_hash(task),
        original_due_at=expected_due,
        legacy_predecessor_job_id=previous.id if previous else None,
        writer="native",
        generation=1,
        next_due_at=expected_due,
    )
    if proof is not None:
        from app.services.social import protected_brief_handoff as protected

        selected.definition_hash = protected.definition(task, selected, proof)
    db.add(selected)
    task.is_active, task.next_run_at = False, None
    return row


async def _commit_switch(db, task, row):
    await db.flush()
    from app.services.planner.legacy_migration import compatibility_writer

    await compatibility_writer.refresh_agent(db, task)
    return row.id


def _switch_actor(user_id, expected_due, now):
    from app.services.social.native_morning_brief import _tenant

    tenant = _tenant()
    require_actor(tenant, user_id)
    _require(
        settings.NATIVE_MORNING_BRIEF_ENABLED
        and all(isinstance(t, datetime) and t.utcoffset() is not None for t in (now, expected_due))
        and now < expected_due,
        "brief_writer_future_cursor_required",
    )
    return tenant


async def _protected_history(db, task, schedule, job_ids, event_ids):
    # No table-wide lock on the ordinary-shaped path. Only the exact alias
    # can produce legacy claims, and the real worker requires the persisted
    # selector claim. An unbound low-level job has no publication authority.
    jobs = list(await db.scalars(select(Job.id).filter_by(tenant_id=task.tenant_id, agent_task_id=task.id).limit(3)))
    _require(set(jobs) == set(job_ids), "brief_writer_drain_required")
    recipients = select(NotificationReceipt.notification_id).filter_by(user_id=schedule.user_id)
    events = list(
        await db.scalars(
            select(Notification.id)
            .where(
                Notification.tenant_id == task.tenant_id,
                or_(
                    (Notification.related_entity_type == _LEGACY_EVENT) & (Notification.related_entity_id == task.id),
                    Notification.related_entity_type.in_((_LEGACY_EVENT, NATIVE_EVENT))
                    & Notification.id.in_(recipients),
                ),
            )
            .limit(5)
        )
    )
    _require(set(events) == set(event_ids), "brief_writer_history_unbound")
    await _no_external(db, task.tenant_id, schedule.user_id, event_ids, protected=True)


async def _switch_history(
    db, task, schedule, previous, original_due, expected_due, now, *, protected=False, native_events=(), native_jobs=()
):
    _require(_next(schedule, now) == expected_due, "brief_writer_cadence_disagreement")
    _require(
        (await legacy.delivery_window(db, schedule.user_id, schedule.timezone, now=expected_due))[0] is None,
        "brief_writer_preferences_hold",
    )
    events = list(native_events)
    if previous is not None:
        events.append(await _old_receipt(db, task, schedule, previous, original_due, nowait=protected))
    legacy_jobs = [previous.id] if previous is not None else []
    if protected:
        await _protected_history(db, task, schedule, legacy_jobs, events)
    else:
        await _drained(db, task.tenant_id, schedule.user_id, [*legacy_jobs, *native_jobs], events)


async def _restored_boundary(db, task, row, schedule, selected, *, publishing=None):
    due = _next(schedule, _next(schedule, selected.original_due_at))
    if publishing is None:
        _require(due == selected.next_due_at, "brief_writer_native_cursor_changed")
    else:
        _require(
            due <= publishing.run_at < _next(schedule, due) == selected.next_due_at,
            "brief_writer_native_cursor_changed",
        )
    slots = await _slots(db, selected.tenant_id, selected.user_id)
    events = await _native_history(db, selected, row, schedule, slots, restored=True)
    jobs = [publishing.id] if publishing is not None else []
    if selected.legacy_predecessor_job_id is not None:
        previous = await _job(db, selected.tenant_id, selected.legacy_predecessor_job_id, nowait=True)
        jobs.append(previous.id)
        events.append(await _old_receipt(db, task, schedule, previous, selected.original_due_at, nowait=True))
    await _protected_history(db, task, schedule, jobs, events)


async def _reverse(db, selected, slots, expected_due, now, *, protected=False):
    task, row, schedule = await _pair(db, selected, writer="native")
    _require(selected.next_due_at == expected_due, "brief_writer_native_cursor_changed")
    previous = (
        await _job(db, selected.tenant_id, selected.legacy_predecessor_job_id, nowait=protected)
        if selected.legacy_predecessor_job_id is not None
        else None
    )
    if protected:
        _require(len(slots) == _NATIVE_WINDOWS, "brief_writer_two_windows_required")
    events = await _native_history(db, selected, row, schedule, slots)
    await _switch_history(
        db,
        task,
        schedule,
        previous,
        selected.original_due_at,
        expected_due,
        now,
        protected=protected,
        native_events=events,
        native_jobs=[slot.job_id for slot in slots],
    )
    row.enabled = row.inbox_consent = False
    row.next_due_at = None
    task.is_active, task.next_run_at = True, expected_due
    selected.writer = "legacy"
    selected.generation += 1
    selected.claim_job_id = selected.claim_generation = None
    return await _commit_switch(db, task, row)


async def _reverse_protected(tenant, user_id, expected_due, now):
    from app.services.social import protected_brief_handoff as protected
    from app.services.social.native_morning_brief import _admission_fence

    try:
        async with async_session_maker() as db, db.begin():
            await _admission_fence(db, tenant, user_id, protected=True)
            selected = await get_writer(db, tenant, user_id)
            protected.require(selected is not None and protected.bound(selected.definition_hash))
            slots = await _slots(db, tenant, user_id)
            return await _reverse(db, selected, slots, expected_due, now, protected=True)
    except DBAPIError as error:
        if not protected.busy(error):
            raise
        raise protected.ProtectedBriefHeld(protected.HOLD) from None


async def move_writer(user_id, *, expected_due, now, reverse=False):
    """Commit one strictly disposable fixture tenure and its proved reversal."""
    from app.services.social.native_morning_brief import _admission_fence, _recipient
    from app.services.social.protected_brief_handoff import bound

    _enabled()
    tenant = _switch_actor(user_id, expected_due, now)
    _require(type(reverse) is bool, "brief_writer_future_cursor_required")
    async with async_session_maker() as db, db.begin():
        await _private(db)
        recipient = await _admission_fence(db, tenant, user_id)
        selected = await get_writer(db, tenant, user_id)
        slots = await _slots(db, tenant, user_id)
        _require(reverse == (selected is not None), "brief_writer_transition_unavailable")
        if reverse:
            _require(not bound(selected.definition_hash), "brief_writer_transition_unavailable")
            return await _reverse(db, selected, slots, expected_due, now)
        _require(not slots, "brief_writer_alias_unproven")
        task, schedule, previous = await _enrollment_alias(db, tenant, user_id, expected_due)
        await _recipient(db, schedule, recipient)
        await _switch_history(db, task, schedule, previous, expected_due, expected_due, now)
        row = await _enroll(db, task, schedule, previous, expected_due)
        return await _commit_switch(db, task, row)
