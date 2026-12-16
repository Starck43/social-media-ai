"""One committed digest custody rehearsal; unavailable on an ordinary application database."""

from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest, new
from json import dumps

from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentTask, DigestRun, DigestSubscription, DigestSubscriptionBatch, Job, Tenant, TenantChannel
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer
from app.models.managers.job_manager import JobManager
from app.models.managers.personal_billing_manager import PersonalBillingUnavailable
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.models.planner import TaskPlanRevision, TaskRun
from app.models.planner.legacy import LegacyTaskId
from app.models.scheduling.agent_task import agent_task_sources
from app.services.billing.payer import resolve_scheduled_task_payer
from app.services.digest import native_subscriptions as native
from app.services.digest import subscriptions
from app.services.digest.checkpoint_store import _destination
from app.services.digest.checkpoints import CheckpointError, load_checkpoint, reconstruct_html_parts
from app.services.digest.html_parts import SPLITTER_VERSION
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.services.planner.canonical_tasks import task_service
from app.services.task_execution_plans import _permits
from app.services.task_run_results import visible_artifacts
from app.tasks.cron import resolve_tz
from app.types import ActionType


def _require(value, reason):
    if not value:
        raise PermissionError(reason)


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("digest_custody_requires_aware_time")
    return value.astimezone(timezone.utc)


def _epoch(secret, original_due, identity):
    """Bind the stored epoch to confirmed original authority, not caller-supplied approval."""
    blob = dumps(["digest-custody-fixture-v1", _utc(original_due).isoformat(), *identity], separators=(",", ":"))
    return new(secret.encode(), blob.encode(), sha256).hexdigest()[:32]


async def _isolated(db):
    _require(
        settings.DB_SCHEMA == "t12_drill"
        and settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED
        and settings.PERSONAL_BILLING_ENABLED
        and not settings.USER_SERVICE_PLANS_ENABLED,
        "digest_custody_requires_isolated_mode",
    )
    _require(
        await db.scalar(text("SELECT inet_server_addr() IS NULL AND current_setting('listen_addresses') = ''")),
        "digest_custody_requires_private_socket",
    )


async def _payer(db, sub, user_id):
    """Fence the same payer/account that legacy execution will resolve."""
    consent = await db.scalar(
        select(TaskBillingPayer)
        .filter_by(tenant_id=sub.tenant_id, agent_task_id=sub.schedule_id)
        .order_by(TaskBillingPayer.consent_version.desc())
        .limit(1)
        .with_for_update(read=True, nowait=True)
    )
    _require(
        consent and consent.payer_user_id == consent.consented_by_user_id == user_id, "digest_custody_payer_denied"
    )
    account = await db.scalar(
        select(PersonalBillingAccount).filter_by(user_id=user_id).with_for_update(read=True, nowait=True)
    )
    _require(account and account.is_active, "digest_custody_payer_denied")
    try:
        resolved = await resolve_scheduled_task_payer(task_id=sub.schedule_id, tenant_id=sub.tenant_id)
    except (PermissionError, PersonalBillingUnavailable):
        raise PermissionError("digest_custody_payer_denied") from None
    _require(resolved.id == account.id and resolved.user_id == user_id, "digest_custody_payer_denied")
    return consent.id, consent.consent_version, account.id


async def _guarded_pair(db, tenant_id, subscription_id, *, restored_successor=False):
    # Keep the canonical User-before-workspace order for the operator.
    identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    await JobManager.lock_source_admission(db, tenant_id)
    _require(
        identity[0] == tenant_id
        and identity[2] == "owner"
        and task_service.action_allowed(identity, ActionType.UPDATE)
        and all(
            _permits(identity, model, action)
            for model, action in (
                ("agenttask", ActionType.UPDATE),
                ("digestrun", ActionType.CREATE),
                ("source", ActionType.VIEW),
                ("aianalytics", ActionType.VIEW),
            )
        ),
        "digest_custody_owner_required",
    )
    sub_query = (
        select(DigestSubscription).filter_by(tenant_id=tenant_id, id=subscription_id).with_for_update(nowait=True)
    )
    if restored_successor:
        # Scope discovery can precede the actor/workspace locks. Re-read the
        # subscription after claiming it instead of retaining stale ORM state.
        sub_query = sub_query.execution_options(populate_existing=True)
    sub = await db.scalar(sub_query)
    _require(
        sub and sub.is_active and sub.creator_id == identity[1] and not sub.last_error,
        "digest_custody_subscription_unavailable",
    )
    alias = await db.scalar(
        select(AgentTask).filter_by(tenant_id=tenant_id, id=sub.schedule_id).with_for_update(nowait=True)
    )
    task = await task_service._task(db, sub.task_id, identity, lock=True)
    workspace = await db.get(Tenant, tenant_id)
    _require(
        alias
        and alias.name == f"task-digest:{task.id}"
        and alias.job_type == subscriptions.JOB_TYPE
        and task.owner_user_id == identity[1]
        and workspace
        and workspace.is_active
        and workspace.plan_holder_user_id == identity[1]
        and (
            (
                restored_successor
                and alias.last_run_at is not None
                and alias.last_status == "queued"
                and not alias.last_error
            )
            or (
                not restored_successor
                and (alias.last_run_at, alias.last_status, alias.last_error) == (None, None, None)
            )
        ),
        "digest_custody_alias_mismatch",
    )
    unmapped = await db.scalar(
        select(LegacyTaskId.id).filter_by(tenant_id=tenant_id, legacy_namespace="agent", legacy_id=alias.id)
    )
    linked = await db.scalar(
        select(agent_task_sources.c.source_id).where(agent_task_sources.c.agent_task_id == alias.id).limit(1)
    )
    _require(unmapped is None and linked is None, "digest_custody_non_pristine_alias")
    revision = await db.scalar(
        select(TaskPlanRevision.revision)
        .filter_by(tenant_id=tenant_id, task_id=task.id)
        .order_by(TaskPlanRevision.revision.desc())
        .limit(1)
    )
    _require(type(revision) is int and revision > 0, "digest_custody_plan_required")
    targets = list(
        await db.scalars(
            select(TenantChannel)
            .filter_by(tenant_id=tenant_id, is_active=True, is_digest_target=True)
            .order_by(TenantChannel.id)
            .with_for_update(read=True, nowait=True)
        )
    )
    _require(len(targets) == 1, "digest_custody_recipient_unavailable")
    target = targets[0]
    payer = await _payer(db, sub, identity[1])
    zone = resolve_tz(workspace)
    proof = (
        tenant_id,
        sub.id,
        task.id,
        task.version,
        revision,
        alias.id,
        identity[1],
        sub.period,
        zone,
        target.id,
        target.channel,
        target.chat_id,
        *payer,
    )
    return sub, alias, proof, zone, identity, target


async def _drained(db, sub):
    # Low-level enqueue does not share the workspace gate. The disposable DB
    # permits a short NOWAIT queue fence while switching, never during a send.
    await db.execute(text('LOCK TABLE "t12_drill"."jobs" IN SHARE ROW EXCLUSIVE MODE NOWAIT'))
    pending = await db.scalar(
        select(Job.id).filter_by(tenant_id=sub.tenant_id).where(Job.status.in_(("pending", "running"))).limit(1)
    )
    old_job = await db.scalar(select(Job.id).filter_by(tenant_id=sub.tenant_id, agent_task_id=sub.schedule_id).limit(1))
    old_run = await db.scalar(
        select(DigestRun.id).filter_by(tenant_id=sub.tenant_id, agent_task_id=sub.schedule_id).limit(1)
    )
    _require(pending is None, "digest_custody_requires_drain")
    _require(old_job is None and old_run is None, "digest_custody_unbound_legacy_history")


async def _still_visible(db, sub, batch, identity):
    if not batch.analysis_ids:
        return
    visible = set()
    for run in await db.scalars(
        select(TaskRun)
        .filter_by(tenant_id=sub.tenant_id, task_id=sub.task_id)
        .where(TaskRun.admitted_inputs_encrypted != "")
    ):
        visible.update(ref["id"] for ref in await visible_artifacts(db, run, identity) if ref["kind"] == "analysis")
    _require(set(batch.analysis_ids).issubset(visible), "digest_custody_source_access_changed")


async def _verify_settled_recipient(db, sub, batch, binding):
    if batch.status == "skipped":
        _require(
            batch.analysis_ids == [] and batch.run_id is None and batch.generation is None,
            "digest_custody_missing_native_receipt",
        )
        return
    _require(batch.status == "sent" and batch.run_id is not None, "digest_custody_missing_native_receipt")
    run = await db.scalar(
        select(DigestRun)
        .filter_by(
            id=batch.run_id,
            tenant_id=sub.tenant_id,
            agent_task_id=None,
            period=sub.period,
            period_start=batch.period_start,
            period_end=batch.period_end,
            status="sent",
        )
        .with_for_update(read=True, nowait=True)
        .execution_options(populate_existing=True)
    )
    _require(run is not None, "digest_custody_missing_native_receipt")
    try:
        state = load_checkpoint(
            run.delivery_state,
            run_id=batch.run_id,
            tenant_id=sub.tenant_id,
            generation=batch.generation,
            content=run.content,
            splitter=SPLITTER_VERSION,
        )
        reconstruct_html_parts(state, run.content)
    except CheckpointError:
        raise PermissionError("digest_custody_missing_native_receipt") from None
    targets = state["targets"]
    _require(
        [(target["binding_id"], target["channel"], target["destination_id"]) for target in targets]
        == [(binding.id, binding.channel, _destination(binding.chat_id))]
        and all(part["status"] == "sent" for part in targets[0]["parts"]),
        "digest_custody_checkpoint_recipient_mismatch",
    )


async def _bounded_reversal_history(db, sub, occurrences, batches, binding, identity, *, expect_two_settled, now):
    count = 2 if expect_two_settled else 1
    _require(
        len(occurrences) == len(batches) == count
        and {row.batch_id for row in occurrences} == {batch.id for batch in batches}
        and occurrences[-1].job_id == sub.native_last_job_id,
        "digest_custody_missing_native_receipt",
    )
    try:
        latest = native._occurrence(sub, occurrences[-1])
        slots = [latest]
        if expect_two_settled:
            first = native._receipt_occurrence(sub, occurrences[0])
            _require(first.next_due == latest.due_at <= now, "digest_custody_unproven_cadence")
            slots.insert(0, first)
    except ValueError:
        raise PermissionError("digest_custody_unproven_cadence") from None

    for receipt, slot in zip(occurrences, slots, strict=True):
        batch = await native._settled_receipt(db, sub, receipt, slot)
        await _verify_settled_recipient(db, sub, batch, binding)
        await _still_visible(db, sub, batch, identity)
    return slots[0].due_at


async def move_digest_custody(subscription_id, *, expected_due, now, reverse=False, expect_two_settled=False):
    """Transfer or reverse an explicitly bounded isolated claim, retaining all delivery evidence."""
    tenant_id = subscriptions._tenant()
    _require(type(subscription_id) is int and subscription_id > 0, "digest_custody_subscription_unavailable")
    _require(type(reverse) is bool and _utc(expected_due) > _utc(now), "digest_custody_due_not_future")
    _require(
        type(expect_two_settled) is bool and (reverse or not expect_two_settled),
        "digest_custody_unsupported_expectation",
    )
    async with async_session_maker() as db, db.begin():
        await _isolated(db)
        sub, alias, proof, zone, identity, binding = await _guarded_pair(db, tenant_id, subscription_id)
        from app.services.digest import manual_subscriptions

        manual = await manual_subscriptions.retained_intent(db, sub, lock=True)
        _require(
            manual is None or (reverse and not expect_two_settled), "digest_custody_manual_history_requires_review"
        )
        DigestOccurrence(sub.period, zone, expected_due)
        await _drained(db, sub)
        # Read one more candidate than the approved bound so extra history
        # produces HOLD rather than being silently truncated.
        probe_limit = 3 if expect_two_settled else 2
        batches = list(
            await db.scalars(
                select(DigestSubscriptionBatch)
                .filter_by(tenant_id=tenant_id, subscription_id=sub.id)
                .order_by(DigestSubscriptionBatch.period_start, DigestSubscriptionBatch.id)
                .limit(probe_limit)
                .with_for_update(nowait=True)
            )
        )
        occurrences = list(
            await db.scalars(
                select(DigestSubscriptionOccurrence)
                .filter_by(tenant_id=tenant_id, subscription_id=sub.id)
                .order_by(DigestSubscriptionOccurrence.due_at, DigestSubscriptionOccurrence.job_id)
                .limit(probe_limit)
                .with_for_update(nowait=True)
            )
        )

        if not reverse:
            _require(
                alias.is_active
                and alias.next_run_at == expected_due
                and (sub.native_epoch, sub.native_due_at, sub.native_timezone, sub.native_last_job_id) == (None,) * 4,
                "digest_custody_legacy_cursor_changed",
            )
            _require(
                not batches and not occurrences and sub.last_sent_at is None and sub.last_analysis_id is None,
                "digest_custody_unbound_legacy_history",
            )
            alias.is_active, alias.next_run_at = False, None
            sub.native_epoch = _epoch(settings.SECRET_KEY, expected_due, proof)
            sub.native_due_at, sub.native_timezone = expected_due, zone
            await db.flush()
            await native._authority(db, sub)
        else:
            _require(
                sub.native_epoch and sub.native_due_at == expected_due and sub.native_timezone == zone,
                "digest_custody_native_cursor_changed",
            )
            await native._authority(db, sub)
            if manual is not None:
                _require(
                    len(occurrences) == len(batches) == 1 and occurrences[0].batch_id == batches[0].id,
                    "digest_custody_manual_history_requires_review",
                )
                try:
                    original_due = await manual_subscriptions.verify_adopted_for_reversal(
                        db, sub, manual, occurrences[0], proof, identity, binding
                    )
                except PermissionError:
                    raise PermissionError("digest_custody_manual_history_requires_review") from None
            elif not occurrences:
                _require(
                    not expect_two_settled
                    and not batches
                    and sub.native_last_job_id is None
                    and sub.last_sent_at is None
                    and sub.last_analysis_id is None,
                    "digest_custody_missing_native_receipt",
                )
                original_due = expected_due
            else:
                original_due = await _bounded_reversal_history(
                    db, sub, occurrences, batches, binding, identity, expect_two_settled=expect_two_settled, now=now
                )
            _require(
                compare_digest(sub.native_epoch, _epoch(settings.SECRET_KEY, original_due, proof)),
                "digest_custody_authority_changed",
            )
            if occurrences:
                from app.services.digest.restored_subscriptions import marker_at_reversal

                alias.payload = marker_at_reversal(sub, expected_due, zone, occurrences, proof, manual=manual)
            sub.native_epoch = sub.native_due_at = sub.native_timezone = sub.native_last_job_id = None
            alias.is_active, alias.next_run_at = True, expected_due
        return expected_due
