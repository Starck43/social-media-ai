"""Read-only signed Inbox preflight; callable only in the disposable test lane."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select, text

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import permission_scope
from app.models import (
    ActionAuditEvent,
    AgentTask,
    Job,
    MorningBriefOccurrence,
    MorningBriefSettings,
    Notification,
    NotificationDelivery,
    NotificationReceipt,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.notifications.morning_brief import MorningBriefWriter
from app.services.social import brief_schedule as legacy
from app.services.social import native_morning_brief as native
from app.services.social.brief_history import _decode_published_window, _message_token
from app.services.social.morning_brief import local_window, require_actor
from app.services.social.native_brief_intent import NATIVE_EVENT, NativeIntent, next_local_due, verify_intent
from app.tasks.schedule_storage import legacy_schedules_available
from app.types import NotificationType
from scripts.rehearse_task_fence import _check_target

LEGACY_EVENT = "social_morning_brief"


@dataclass(frozen=True)
class BriefPreflight:
    verdict: str
    reason: str
    writer: str | None = None
    due_at: datetime | None = None
    predecessor: str | None = None


class _Hold(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise _Hold(reason)


def _agreed_next(schedule, after):
    old = legacy.next_occurrence(schedule, after=after)
    new = next_local_due(schedule, after)
    _require(old == new, "cadence_disagreement")
    return old


async def _authorized_recipient(db, tenant, user, actor):
    roles = list(
        await db.scalars(
            select(WorkspaceRole.codename)
            .select_from(TenantUser)
            .outerjoin(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
            .join(User, User.id == TenantUser.user_id)
            .join(Tenant, Tenant.id == TenantUser.tenant_id)
            .where(
                TenantUser.tenant_id == tenant,
                TenantUser.user_id == user,
                TenantUser.channel == "web",
                TenantUser.is_active.is_(True),
                User.is_active.is_(True),
                Tenant.is_active.is_(True),
            )
            .limit(2)
        )
    )
    _require(len(roles) == 1 and roles[0] is not None, "recipient_unavailable")
    return permission_scope(actor, member_grants=workspace_grants(roles[0]))


async def _published(db, schedule, event, predecessor_due):
    now = datetime.now(legacy.UTC)
    receipts = list(await db.scalars(select(NotificationReceipt).filter_by(notification_id=event.id).limit(2)))
    _require(
        event.notification_type == NotificationType.SYSTEM_UPDATE
        and event.expires_at is not None
        and event.expires_at > now
        and len(receipts) == 1
        and receipts[0].user_id == schedule.user_id
        and receipts[0].dismissed_at is None,
        "personal_receipt_unproven",
    )
    _require(
        receipts[0].snoozed_until is None or receipts[0].snoozed_until <= now,
        "personal_receipt_unproven",
    )
    token = _message_token(event)
    signed = _decode_published_window(token, tenant_id=schedule.tenant_id, user_id=schedule.user_id)
    _require(
        signed is not None
        and signed.schedule == schedule
        and signed.origin == (event.related_entity_type, event.related_entity_id)
        and (signed.start, signed.end) == local_window(predecessor_due, schedule.timezone, schedule.days)
        and event.dedup_key == legacy.idempotency_key(schedule, start=signed.start, end=signed.end),
        "signed_window_unproven",
    )
    return token


async def _legacy_predecessor(db, task, schedule, job, event):
    _require(job.agent_task_id == task.id and job.job_type == "social.brief", "legacy_job_unbound")
    _require(isinstance(job.payload, dict), "legacy_job_unbound")
    raw = job.payload.get("scheduled_for")
    _require(isinstance(raw, str), "legacy_job_unbound")
    try:
        due = datetime.fromisoformat(raw)
    except ValueError:
        raise _Hold("legacy_job_unbound") from None
    _require(
        due.utcoffset() is not None
        and job.payload.get("signed_config") == task.payload["signed_config"]
        and legacy.verify_occurrence_token(
            job.payload.get("occurrence_token"),
            tenant_id=task.tenant_id,
            task_id=task.id,
            config_token=task.payload["signed_config"],
            scheduled_for=due,
        ),
        "legacy_job_unbound",
    )
    evidence = list(
        await db.scalars(
            select(ActionAuditEvent.id)
            .filter_by(
                tenant_id=task.tenant_id,
                job_id=job.id,
                action="scheduling.task_admit",
                actor_kind="scheduler",
                outcome="succeeded",
                resource_kind="agent_task",
                resource_id=str(task.id),
            )
            .limit(2)
        )
    )
    _require(len(evidence) == 1, "legacy_admission_unproven")
    _require(
        (event.related_entity_type, event.related_entity_id) == (LEGACY_EVENT, task.id)
        and legacy.report_window_from_message(event, task=task, user_id=schedule.user_id)
        == local_window(due, schedule.timezone, schedule.days),
        "legacy_window_unproven",
    )
    await _published(db, schedule, event, due)
    return due


async def _native_predecessor(db, row, schedule, slot, job, event):
    _require(
        slot is not None
        and job.agent_task_id is None
        and job.job_type == native.JOB_TYPE
        and (slot.settings_id, slot.settings_revision) == (row.id, row.revision)
        and (slot.job_id, slot.notification_id) == (job.id, event.id)
        and (event.related_entity_type, event.related_entity_id) == (NATIVE_EVENT, slot.id),
        "native_occurrence_unbound",
    )
    signed = verify_intent(slot.intent_token, tenant_id=row.tenant_id, user_id=row.user_id)
    _require(
        signed == NativeIntent(row.id, row.revision, slot.id, schedule, slot.due_at)
        and signed.window[1] == slot.local_date
        and await _published(db, schedule, event, slot.due_at) == slot.intent_token,
        "native_window_unproven",
    )
    return slot.due_at


async def _inspect(db, tenant, user, actor, as_of, observed_due):
    with await _authorized_recipient(db, tenant, user, actor):
        # Missing alias storage cannot prove that the native writer is exclusive.
        try:
            live = await legacy_schedules_available(db)
        except RuntimeError as error:
            raise _Hold("writer_identity_unbound") from error
        _require(live, "writer_identity_unbound")
        # The one-recipient comparison cannot prove exclusivity for an
        # enrolled or held writer, even when its alias or settings are gone.
        enrolled = select(MorningBriefWriter.user_id).where(MorningBriefWriter.tenant_id == tenant).exists()
        _require(not await db.scalar(select(enrolled)), "writer_identity_unbound")
        slots = list(
            await db.scalars(select(MorningBriefOccurrence).filter_by(tenant_id=tenant, user_id=user).limit(2))
        )
        aliases = list(
            await db.scalars(select(AgentTask).filter_by(tenant_id=tenant, job_type="social.brief").limit(2))
        )
        row = await db.scalar(select(MorningBriefSettings).filter_by(tenant_id=tenant, user_id=user))
        _require(len(aliases) <= 1 and not (aliases and row), "writer_identity_unbound")
        _require(len(slots) <= 1 and not (aliases and slots), "occurrence_unbound")
        slot = slots[0] if slots else None
        if aliases:
            task = aliases[0]
            schedule, writer, saved_due = legacy.schedule_for_task(task), "legacy", task.next_run_at
            _require(task.is_active and not task.dry_run and not task.last_error, "legacy_schedule_unavailable")
        else:
            _require(row is not None and row.enabled and row.inbox_consent, "native_settings_unavailable")
            schedule, writer, saved_due = native._definition(row), "native", row.next_due_at
        _require(
            schedule.user_id == user and schedule.channel == "inbox" and schedule.notify_confirmed is True,
            "signed_inbox_consent_unproven",
        )
        legacy.require_configuring_actor(schedule)
        _require(_agreed_next(schedule, as_of) == saved_due == observed_due, "due_changed")
        _require(
            (await legacy.delivery_window(db, user, schedule.timezone, now=saved_due))[0] is None,
            "inbox_preferences_block_due",
        )
        # One declared synthetic Inbox recipient per lane. An alias-free brief Job
        # without a known owned slot is not assumed to belong to another recipient.
        job_ids = list(
            await db.scalars(
                select(Job.id)
                .where(Job.tenant_id == tenant, Job.job_type.in_(("social.brief", native.JOB_TYPE)))
                .limit(2)
            )
        )
        _require(len(job_ids) <= 1, "job_history_unbound")
        job = None
        if job_ids:
            scoped = select(Job).filter_by(tenant_id=tenant, id=job_ids[0])
            if writer == "legacy":
                scoped = scoped.filter_by(job_type="social.brief", agent_task_id=task.id)
            else:
                _require(slot is not None and slot.job_id == job_ids[0], "job_history_unbound")
                scoped = scoped.filter_by(job_type=native.JOB_TYPE, agent_task_id=None)
            job = await db.scalar(scoped)
            _require(job is not None, "job_history_unbound")
        _require(job is None or job.status == "done", "predecessor_unsettled")
        _require(slot is None or slot.notification_id is not None, "predecessor_unsettled")

        personal_ids = select(NotificationReceipt.notification_id).filter_by(user_id=user)
        origin = (
            (Notification.related_entity_type == LEGACY_EVENT) & (Notification.related_entity_id == task.id)
            if writer == "legacy"
            else (
                (Notification.related_entity_type == NATIVE_EVENT) & (Notification.related_entity_id == slot.id)
                if slot is not None
                else False
            )
        )
        event_filter = (
            Notification.tenant_id == tenant,
            Notification.related_entity_type.in_((LEGACY_EVENT, NATIVE_EVENT)),
        )
        # Even a pending/unknown external attempt without a currently visible
        # personal receipt keeps an Inbox-only preflight on HOLD.
        external = await db.scalar(
            select(NotificationDelivery.id)
            .join(Notification, Notification.id == NotificationDelivery.notification_id)
            .where(*event_filter, NotificationDelivery.user_id == user)
            .limit(1)
        )
        _require(external is None, "external_history_present")
        events = list(
            await db.scalars(
                select(Notification).where(*event_filter, or_(Notification.id.in_(personal_ids), origin)).limit(2)
            )
        )
        if job is None and not events and slot is None:
            _require(writer == "native" or task.last_run_at is None, "pristine_history_unproven")
            return BriefPreflight("EVIDENCE_ONLY", "matching_due", writer, saved_due, "unused")
        _require(job is not None and len(events) == 1, "predecessor_unbound")
        event = events[0]
        _require(
            job.initiated_by_user_id is None
            and job.task_run_id is None
            and isinstance(job.result, dict)
            and job.result.get("status") == "queued"
            and type(job.result.get("notification_id")) is int
            and job.result["notification_id"] == event.id,
            "predecessor_unsettled",
        )
        previous_due = (
            await _legacy_predecessor(db, task, schedule, job, event)
            if writer == "legacy"
            else await _native_predecessor(db, row, schedule, slot, job, event)
        )
        _require(
            previous_due <= job.run_at <= as_of
            and _agreed_next(schedule, previous_due - timedelta(microseconds=1)) == previous_due
            and _agreed_next(schedule, previous_due) == saved_due
            and _agreed_next(schedule, job.run_at) == saved_due,
            "first_unconsumed_due_unproven",
        )
        return BriefPreflight("EVIDENCE_ONLY", "matching_due", writer, saved_due, "settled")


async def inspect_brief_custody(tenant_id, user_id, *, as_of, observed_due):
    """Return only current evidence; never a token, new authority, or permission to switch."""
    if settings.DB_SCHEMA != "t12_drill":
        return BriefPreflight("HOLD", "private_fixture_required")
    try:
        actor = require_actor(tenant_id, user_id)
        _require(
            all(isinstance(value, datetime) and value.utcoffset() is not None for value in (as_of, observed_due))
            and observed_due > as_of,
            "future_observed_due_required",
        )
        async with async_session_maker() as db, db.begin():
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            try:
                await _check_target(db)
            except RuntimeError:
                return BriefPreflight("HOLD", "private_fixture_required")
            return await _inspect(db, tenant_id, user_id, actor, as_of, observed_due)
    except _Hold as exc:
        return BriefPreflight("HOLD", str(exc))
    except PermissionError:
        return BriefPreflight("HOLD", "recipient_unavailable")
    except (ValueError, OverflowError):
        return BriefPreflight("HOLD", "signed_configuration_unproven")
