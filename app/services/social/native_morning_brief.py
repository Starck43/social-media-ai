"""Dormant native inbox-only schedule. No worker poller, manual path or external transport."""

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, permission_scope
from app.core.tenant_context import current_tenant_id, is_bypass
from app.jobs.progress import current_claim
from app.models import (
    Job,
    MorningBriefOccurrence,
    MorningBriefSettings,
    Notification,
    NotificationReceipt,
    Tenant,
    TenantUser,
    User,
    WorkspaceRole,
)
from app.models.managers.job_manager import JobManager
from app.services.social import brief_writer, protected_brief_handoff
from app.services.social.brief_schedule import (
    BRIEF_LINK,
    configure,
    delivery_window,
    idempotency_key,
    require_configuring_actor,
    schedule_for_task,
)
from app.services.social.morning_brief import local_window
from app.services.social.native_brief_intent import (
    NATIVE_EVENT,
    NativeIntent,
    local_due,
    next_local_due,
    sign_intent,
    verify_intent,
)
from app.tasks.schedule_storage import delivery_paused
from app.types import NotificationType

JOB_TYPE = "social.brief.native"
UTC = timezone.utc


def _tenant():
    tenant = current_tenant_id()
    if is_bypass() or type(tenant) is not int or tenant <= 0:
        raise PermissionError("native_brief_workspace_required")
    return tenant


def _require(condition, code):
    if not condition:
        raise PermissionError(code)


def _definition(row):
    return configure(
        row.tenant_id,
        row.user_id,
        local_time=row.local_time,
        timezone_name=row.timezone_name,
        days=row.days,
        channel="inbox",
        notify_confirmed=row.inbox_consent,
    )


async def _admission_fence(db, tenant_id, user_id, *, protected=False):
    """Take the same lock order as the team/payer writers for the active mode."""
    recipient = select(User).filter_by(id=user_id, is_active=True).execution_options(populate_existing=True)
    if protected:
        protected_brief_handoff.enabled()
    if not settings.USER_SERVICE_PLANS_ENABLED:
        # Legacy membership writes intentionally take Tenant before User.
        await JobManager.lock_source_admission(db, tenant_id)
        return await db.scalar(recipient.with_for_update(read=True, nowait=protected))

    holder_id = await db.scalar(select(Tenant.plan_holder_user_id).where(Tenant.id == tenant_id))
    _require(type(holder_id) is int and holder_id > 0, "native_brief_payer_unavailable")
    locked_recipient = None
    # Plan management locks multiple accounts in ascending User.id order.
    for account_id in sorted({user_id, holder_id}):
        query = recipient if account_id == user_id else select(User).filter_by(id=account_id)
        account = await db.scalar(query.with_for_update(read=account_id != holder_id))
        _require(account is not None, "native_brief_account_unavailable")
        if account_id == user_id:
            locked_recipient = account
    await JobManager.lock_source_admission(db, tenant_id, expected_plan_holder_id=holder_id)
    return locked_recipient


async def _recipient(db, schedule, user, *, nowait=False):
    tenant = await db.get(Tenant, schedule.tenant_id)
    # Refuse ambiguous web memberships; do not choose a favorable grant.
    member = (
        await db.scalars(
            select(TenantUser)
            .filter_by(tenant_id=schedule.tenant_id, user_id=schedule.user_id, channel="web", is_active=True)
            .with_for_update(read=True, nowait=nowait)
        )
    ).all()
    role = (
        await db.scalar(select(WorkspaceRole).filter_by(id=member[0].role_id).with_for_update(read=True, nowait=nowait))
        if len(member) == 1
        else None
    )
    _require(
        user is not None
        and user.id == schedule.user_id
        and user.is_active
        and tenant is not None
        and tenant.is_active
        and role is not None,
        "native_brief_recipient_unavailable",
    )
    grants = workspace_grants(role.codename)
    with permission_scope(user, member_grants=grants):
        require_configuring_actor(schedule)
    return tenant, member[0], role, grants


async def _require_no_legacy(db, tenant_id, user_id, *, inspect_history=False):
    from app.tasks.maintenance import check_guards

    if await check_guards(db, allow_parked=False):
        from app.models import AgentTask

        # An unresolved or inactive matching alias is not an invitation to publish
        # the same occurrence with another identity. The cutover lane owns this.
        for alias in await db.scalars(select(AgentTask).filter_by(tenant_id=tenant_id, job_type="social.brief")):
            try:
                caller = schedule_for_task(alias)
            except ValueError:
                raise PermissionError("native_brief_legacy_history_unresolved") from None
            _require(caller.user_id != user_id, "native_brief_legacy_owner_present")
    if inspect_history:
        old = await db.scalar(
            select(Notification.id)
            .join(NotificationReceipt, NotificationReceipt.notification_id == Notification.id)
            .where(
                NotificationReceipt.user_id == user_id,
                Notification.tenant_id == tenant_id,
                Notification.related_entity_type == "social_morning_brief",
            )
            .limit(1)
        )
        _require(old is None, "native_brief_legacy_history_unresolved")


async def _stop_protected_settings(db, schedule, expected_revision):
    """Revoke an existing native writer without needing authority to deliver."""
    tenant_id = _tenant()
    actor = get_current_user()
    _require(
        schedule.tenant_id == tenant_id
        and schedule.channel == "inbox"
        and schedule.notify_confirmed is False
        and actor is not None
        and actor.is_active
        and actor.id == schedule.user_id,
        "native_brief_recipient_unavailable",
    )
    require = protected_brief_handoff.require
    try:
        connection = await db.connection()
        require(await connection.get_isolation_level() == "READ COMMITTED")
        # Same workspace row lock as admissions; no plan/payer prerequisite
        # for this negative-only action. All later account locks are NOWAIT
        # so an account-plan writer holding User before Tenant can finish.
        locked = await db.scalar(
            select(Tenant.id).filter_by(id=tenant_id, is_active=True).with_for_update(key_share=True, nowait=True)
        )
        require(locked == tenant_id)
        recipient = await db.scalar(
            select(User).filter_by(id=schedule.user_id, is_active=True).with_for_update(read=True, nowait=True)
        )
        _, _, role, _ = await _recipient(db, schedule, recipient, nowait=True)
        require(str(role.codename) == "owner")
        selected = await brief_writer.get_writer(db, tenant_id, schedule.user_id, nowait=True)
        require(
            selected is not None
            and protected_brief_handoff.bound(selected.definition_hash)
            and selected.writer == "native"
            and selected.generation == 1
        )
        row = await db.scalar(
            select(MorningBriefSettings)
            .filter_by(id=selected.settings_id, tenant_id=tenant_id, user_id=schedule.user_id)
            .with_for_update(nowait=True)
        )
        _require(
            row is not None and row.revision == selected.settings_revision == expected_revision,
            "native_brief_revision_changed",
        )
        _require(
            row.enabled
            and row.inbox_consent
            and (row.local_time, row.timezone_name, row.days)
            == (schedule.local_time, schedule.timezone, schedule.days),
            "brief_writer_configuration_held",
        )
        brief_writer._hold_native(selected)
        row.enabled = row.inbox_consent = False
        row.next_due_at = None
        row.revision += 1
        await db.flush()
        return row
    except DBAPIError as error:
        if not protected_brief_handoff.busy(error):
            raise
        raise protected_brief_handoff.ProtectedBriefHeld(protected_brief_handoff.HOLD) from None


async def save_settings(
    *,
    user_id: int,
    expected_revision: int,
    enabled: bool,
    inbox_consent: bool,
    local_time: str,
    timezone_name: str,
    days: int,
    now: datetime | None = None,
):
    """Only the recipient may opt in or revoke. Saving creates no job or event."""

    def requested_schedule(tenant_id):
        return configure(
            tenant_id,
            user_id,
            local_time=local_time,
            timezone_name=timezone_name,
            days=days,
            channel="inbox",
            notify_confirmed=inbox_consent,
        )

    if not settings.NATIVE_MORNING_BRIEF_ENABLED:
        # A dark master must not stop the recipient from persisting a denial,
        # but all requests other than an exact, self-scoped protected stop
        # still fail before any ordinary settings path or delivery fence.
        tenant_id = current_tenant_id()
        actor = get_current_user()
        _require(
            enabled is False
            and inbox_consent is False
            and type(expected_revision) is int
            and expected_revision >= 0
            and type(tenant_id) is int
            and tenant_id > 0
            and not is_bypass()
            and type(user_id) is int
            and user_id > 0
            and actor is not None
            and actor.is_active
            and actor.id == user_id,
            "native_brief_disabled",
        )
        async with async_session_maker() as db, db.begin():
            try:
                protected = await brief_writer.protected_for_recipient(db, tenant_id, user_id, active_native_only=True)
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) != "42P01":
                    raise
                # An unnumbered schema has no existing protected writer to stop.
                raise PermissionError("native_brief_disabled") from None
            _require(protected, "native_brief_disabled")
            return await _stop_protected_settings(db, requested_schedule(tenant_id), expected_revision)

    if enabled is not False and delivery_paused(JOB_TYPE):
        raise PermissionError("scheduled_delivery_paused")
    tenant_id = _tenant()
    _require(
        type(expected_revision) is int
        and expected_revision >= 0
        and type(enabled) is bool
        and type(inbox_consent) is bool
        and enabled == inbox_consent,
        "native_brief_consent_required",
    )
    schedule = requested_schedule(tenant_id)
    actor = get_current_user()
    _require(actor is not None and actor.is_active and actor.id == user_id, "native_brief_recipient_unavailable")
    async with async_session_maker() as db, db.begin():
        protected = await brief_writer.protected_for_recipient(db, tenant_id, user_id)
        if protected and not enabled:
            return await _stop_protected_settings(db, schedule, expected_revision)
        recipient = await _admission_fence(db, tenant_id, user_id, protected=protected)
        await _recipient(db, schedule, recipient, nowait=protected)
        row = await db.scalar(
            select(MorningBriefSettings)
            .filter_by(tenant_id=tenant_id, user_id=user_id)
            .with_for_update(nowait=protected)
        )
        _require((row.revision if row is not None else 0) == expected_revision, "native_brief_revision_changed")
        await brief_writer.configuration(db, tenant_id, user_id, revoke_native=not enabled, requested=schedule)
        if enabled:
            await _require_no_legacy(db, tenant_id, user_id, inspect_history=True)
            if row is None or not row.enabled:
                from app.services.tenancy.limits import require_schedule_capacity

                await require_schedule_capacity(db, tenant_id)
        if row is None:
            _require(enabled, "native_brief_settings_unavailable")
            row = MorningBriefSettings(tenant_id=tenant_id, user_id=user_id)
            db.add(row)
        row.revision = expected_revision + 1
        row.local_time, row.timezone_name, row.days = schedule.local_time, schedule.timezone, schedule.days
        row.enabled, row.inbox_consent = enabled, inbox_consent
        row.next_due_at = next_local_due(schedule, now or datetime.now(UTC)) if enabled else None
        await db.flush()
        return row


async def admit_due(
    settings_id: int, observed_due: datetime, *, now: datetime, _protected_tick: bool = False
) -> int | None:
    """Freeze one due slot and one alias-free job in the same workspace transaction."""
    if delivery_paused(JOB_TYPE) or not settings.NATIVE_MORNING_BRIEF_ENABLED:
        return None
    _require(
        type(settings_id) is int
        and 0 < settings_id <= 2_147_483_647
        and isinstance(now, datetime)
        and now.utcoffset() is not None,
        "native_brief_invalid_admission",
    )
    tenant_id = _tenant()
    async with async_session_maker() as db, db.begin():
        recipient_id = await db.scalar(
            select(MorningBriefSettings.user_id).filter_by(tenant_id=tenant_id, id=settings_id)
        )
        if recipient_id is None:
            return None
        protected = await brief_writer.protected_for_recipient(db, tenant_id, recipient_id)
        # A nomination is required for protected rows; it cannot claim an
        # unrelated ordinary native schedule, even in the same workspace.
        protected_brief_handoff.require(protected == _protected_tick)
        recipient = await _admission_fence(db, tenant_id, recipient_id, protected=protected)
        row = await db.scalar(
            select(MorningBriefSettings)
            .filter_by(tenant_id=tenant_id, id=settings_id, user_id=recipient_id, enabled=True, inbox_consent=True)
            .with_for_update(nowait=protected)
        )
        if row is None or row.next_due_at != observed_due or row.next_due_at > now:
            return None
        schedule = _definition(row)
        await _recipient(db, schedule, recipient, nowait=protected)
        selected = await brief_writer.native_admission(db, row, now=now, protected_tick=_protected_tick)
        if selected is None:
            await _require_no_legacy(db, tenant_id, row.user_id)
        if (await delivery_window(db, row.user_id, row.timezone_name, now=now))[0] is not None:
            return None
        unsettled = await db.scalar(
            select(MorningBriefOccurrence.id)
            .filter_by(tenant_id=tenant_id, settings_id=row.id, notification_id=None)
            .limit(1)
        )
        _require(unsettled is None, "native_brief_occurrence_unsettled")
        due = row.next_due_at
        _, day = local_window(due, schedule.timezone, schedule.days)
        _require(local_due(schedule, day) == due, "native_brief_invalid_due")
        existing = await db.scalar(
            select(MorningBriefOccurrence.id).filter_by(tenant_id=tenant_id, user_id=row.user_id, local_date=day)
        )
        _require(existing is None, "native_brief_local_day_already_reserved")
        job = await JobManager().enqueue(JOB_TYPE, session=db, run_at=now)
        slot = MorningBriefOccurrence(
            tenant_id=tenant_id,
            settings_id=row.id,
            user_id=row.user_id,
            settings_revision=row.revision,
            due_at=due,
            local_date=day,
            job_id=job.id,
            intent_token="",
        )
        db.add(slot)
        await db.flush()
        slot.intent_token = sign_intent(NativeIntent(row.id, row.revision, slot.id, schedule, due))
        row.next_due_at = next_local_due(schedule, due)
        brief_writer.record_admission(selected, job, row.next_due_at)
        return job.id


async def handle_native_brief(_payload):
    """Only a current real JobClaim and its stored signed occurrence authorize publication."""
    if delivery_paused(JOB_TYPE) or not settings.NATIVE_MORNING_BRIEF_ENABLED:
        return {"status": "skipped", "reason": "native_brief_disabled"}
    tenant_id = _tenant()
    claim = current_claim()
    _require(
        claim is not None
        and claim.tenant_id == tenant_id
        and claim.job_type == JOB_TYPE
        and claim.agent_task_id is None
        and claim.initiated_by_user_id is None,
        "native_brief_claim_required",
    )
    async with async_session_maker() as db, db.begin():
        recipient_id = await db.scalar(
            select(MorningBriefOccurrence.user_id).filter_by(tenant_id=tenant_id, job_id=claim.job_id)
        )
        _require(recipient_id is not None, "native_brief_occurrence_unavailable")
        protected = await brief_writer.protected_for_recipient(db, tenant_id, recipient_id)
        recipient = await _admission_fence(db, tenant_id, recipient_id, protected=protected)
        job = await db.scalar(
            select(Job)
            .filter_by(status="running", task_run_id=None, initiated_by_user_id=None)
            .where(*JobManager._claim_predicates(Job, claim))
            .with_for_update(nowait=protected)
        )
        _require(job is not None, "native_brief_claim_lost")
        slot = await db.scalar(
            select(MorningBriefOccurrence)
            .filter_by(tenant_id=tenant_id, job_id=job.id, user_id=recipient_id)
            .with_for_update(nowait=protected)
        )
        _require(slot is not None, "native_brief_occurrence_unavailable")
        row = await db.scalar(
            select(MorningBriefSettings)
            .filter_by(
                tenant_id=tenant_id,
                id=slot.settings_id,
                user_id=slot.user_id,
                revision=slot.settings_revision,
                enabled=True,
                inbox_consent=True,
            )
            .with_for_update(nowait=protected)
        )
        if row is None:
            return {"status": "skipped", "reason": "native_brief_revision_changed"}
        schedule = _definition(row)
        intent = verify_intent(slot.intent_token, tenant_id=tenant_id, user_id=row.user_id)
        _require(
            intent == NativeIntent(row.id, row.revision, slot.id, schedule, slot.due_at)
            and intent.window[1] == slot.local_date,
            "native_brief_invalid_intent",
        )
        await _recipient(db, schedule, recipient, nowait=protected)
        if slot.notification_id is not None:
            return {"status": "skipped", "reason": "native_brief_already_published"}
        _require(row.next_due_at == next_local_due(schedule, slot.due_at), "native_brief_cursor_changed")
        selected = await brief_writer.native_publication(db, row, slot, job)
        if selected is None:
            await _require_no_legacy(db, tenant_id, row.user_id)
        now = datetime.now(UTC)
        _require(now >= slot.due_at, "native_brief_invalid_due")
        if (await delivery_window(db, row.user_id, row.timezone_name, now=now))[0] is not None:
            return {"status": "skipped", "reason": "native_brief_notification_preference"}
        start, end = intent.window
        key = idempotency_key(schedule, start=start, end=end)
        prior = await db.scalar(select(Notification.id).filter_by(tenant_id=tenant_id, dedup_key=key))
        if prior is not None:
            # Do not reuse a receipt from an unknown delivery or another origin.
            return {"status": "skipped", "reason": "native_brief_window_already_exists"}
        query = urlencode(
            {
                "tz": schedule.timezone,
                "days": schedule.days,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "brief_token": slot.intent_token,
            }
        )
        event = await NotificationReceipt.objects.publish(
            session=db,
            recipient_user_ids=[row.user_id],
            title="Утренний обзор готов",
            message=f"Откройте обзор: {BRIEF_LINK}?{query}",
            notification_type=NotificationType.SYSTEM_UPDATE,
            related_entity_type=NATIVE_EVENT,
            related_entity_id=slot.id,
            dedup_key=key,
            expires_at=now + timedelta(days=30),
        )
        slot.notification_id = event.id
        return {"status": "queued", "notification_id": event.id}
