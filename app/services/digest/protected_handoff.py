"""Unrouted owner confirmation for one protected scheduled digest handoff."""

from contextlib import asynccontextmanager
from datetime import datetime
from hmac import compare_digest, digest
from json import dumps
from secrets import token_hex

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import literal_column, select
from sqlalchemy.exc import DBAPIError

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user, permission_scope
from app.models import AgentTask, DigestRun, DigestSubscription, DigestSubscriptionBatch, Job, Tenant, User
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import native_custody as custody
from app.services.digest import native_subscriptions as native
from app.services.digest import subscriptions
from app.services.digest.subscription_occurrence import DigestOccurrence
from app.services.planner.canonical_tasks import task_service
from app.services.planner.tasks import PlannerUnavailable
from app.types import ActionType

HOLD = "protected_digest_handoff_requires_review"
MAX_CONFIRM_AGE = 300


def _require(value):
    if not value:
        raise PermissionError(HOLD)


def _enabled():
    _require(
        settings.DIGEST_PROTECTED_HANDOFF_ENABLED
        and settings.DIGEST_NATIVE_SUBSCRIPTIONS_ENABLED
        and settings.PERSONAL_BILLING_ENABLED
        and not settings.USER_SERVICE_PLANS_ENABLED
    )


def _signer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="protected-digest-owner-confirmation-v1")


def _stamp(due, proof, *parts):
    message = dumps(
        ["protected-digest-confirmation-v1", custody._utc(due).isoformat(), *parts, *proof],
        separators=(",", ":"),
    )
    return digest(settings.SECRET_KEY.encode(), message.encode(), "sha256").hex()[:32]


def _view(due, proof, alias_version):
    return {"scope": _stamp(due, proof, "review", alias_version)}


def _check_confirmation(value, view):
    _require(isinstance(value, str) and 0 < len(value) <= 1024)
    try:
        proposed = _signer().loads(value, max_age=MAX_CONFIRM_AGE)
    except BadData:
        raise PermissionError(HOLD) from None
    _require(proposed == view)


async def _no_legacy_history(db, sub):
    for query in (
        select(Job.id).filter_by(tenant_id=sub.tenant_id, agent_task_id=sub.schedule_id),
        select(DigestRun.id).filter_by(tenant_id=sub.tenant_id, agent_task_id=sub.schedule_id),
        select(DigestSubscriptionBatch.id).filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id),
        select(DigestSubscriptionOccurrence.job_id).filter_by(tenant_id=sub.tenant_id, subscription_id=sub.id),
    ):
        _require(await db.scalar(query.limit(1)) is None)


async def _reviewable(db, workspace_id, subscription_id, now, *, confirmed=False):
    await prelock_owner(db, workspace_id)
    sub, alias, proof, zone, _, _ = await custody._guarded_pair(db, workspace_id, subscription_id)
    _require(
        ((sub.protected_handoff is not None) == confirmed)
        and sub.native_epoch is None
        and sub.last_sent_at is None
        and sub.last_analysis_id is None
        and alias.is_active
        and alias.next_run_at is not None
        and alias.next_run_at > now
        and alias.cron_expr == subscriptions.PRESETS[sub.period]
        and alias.payload == {}
        and alias.agent_scenario_id is None
        and alias.trigger_type is None
        and alias.trigger_config == {}
        and alias.action_type is None
        and not alias.dry_run
        and alias.launch_key is None
        and alias.launch_fingerprint is None
        and alias.launch_job_id is None
        and alias.rate_limit_per_hour is None
        and alias.cooldown_seconds is None
    )
    await _no_legacy_history(db, sub)
    slot = DigestOccurrence(sub.period, zone, alias.next_run_at)
    alias_version = await db.scalar(
        select(literal_column("agent_tasks.xmin::text"))
        .select_from(AgentTask)
        .filter_by(tenant_id=workspace_id, id=alias.id)
    )
    _require(alias_version is not None)
    return sub, alias, slot, proof, alias_version


async def review(subscription_id: int, *, now: datetime) -> dict:
    """Return current authenticated owner evidence for this exact pristine subscription."""
    _enabled()
    workspace_id = subscriptions._tenant()
    _require(type(subscription_id) is int and subscription_id > 0)
    async with async_session_maker() as db, db.begin():
        sub, _, slot, proof, version = await _reviewable(db, workspace_id, subscription_id, custody._utc(now))
        return {
            "subscription_id": sub.id,
            "due_at": slot.due_at,
            "confirmation": _signer().dumps(_view(slot.due_at, proof, version)),
        }


async def confirm(subscription_id: int, *, confirmation: str, now: datetime) -> str:
    """Persist the scoped decision separately from runtime nomination.

    Not a public entry point. This transaction neither creates a job nor
    changes the legacy writer; consumption requires separate full revalidation.
    """
    _enabled()
    workspace_id = subscriptions._tenant()
    _require(type(subscription_id) is int and subscription_id > 0)
    async with async_session_maker() as db, db.begin():
        sub, _, slot, proof, version = await _reviewable(db, workspace_id, subscription_id, custody._utc(now))
        _check_confirmation(confirmation, _view(slot.due_at, proof, version))
        generation = token_hex(16)
        sub.protected_handoff = {
            "mode": "confirmed",
            "generation": generation,
            "origin_due": slot.due_at.isoformat(),
            "proof": _stamp(slot.due_at, proof, "confirmed", generation, version),
        }
        await db.flush()
        return generation


def _mode(sub):
    value = sub.protected_handoff
    return value.get("mode") if isinstance(value, dict) else None


def _record(sub, mode):
    value = sub.protected_handoff
    _require(
        isinstance(value, dict)
        and set(value) == {"mode", "generation", "origin_due", "proof"}
        and _mode(sub) == mode
        and all(isinstance(item, str) and item.isascii() for item in value.values())
        and all(
            len(value[key]) == 32 and all(ch in "0123456789abcdef" for ch in value[key])
            for key in ("generation", "proof")
        )
    )
    try:
        origin = custody._utc(datetime.fromisoformat(value["origin_due"]))
    except ValueError:
        raise PermissionError(HOLD) from None
    _require(origin.isoformat() == value["origin_due"])
    return value, origin


def _active_epoch(origin, proof, generation):
    # Cannot be mistaken for the old fixture-only, hex-only epoch.
    return "p" + _stamp(origin, proof, "native", generation)[1:]


def native_bound(sub):
    epoch = sub.native_epoch
    return sub.protected_handoff is not None or (isinstance(epoch, str) and epoch.startswith("p"))


def _check_record(sub, proof, mode):
    record, origin = _record(sub, mode)
    _require(compare_digest(record["proof"], _stamp(origin, proof, mode, record["generation"])))
    return record, origin


async def transfer(subscription_id: int, *, generation: str, now: datetime) -> None:
    """Consume one owner's persisted approval while the exact old slot is still future."""
    _enabled()
    tenant_id = subscriptions._tenant()
    _require(type(subscription_id) is int and subscription_id > 0)
    async with async_session_maker() as db, db.begin():
        sub, alias, slot, proof, version = await _reviewable(
            db, tenant_id, subscription_id, custody._utc(now), confirmed=True
        )
        record, original = _record(sub, "confirmed")
        _require(
            generation == record["generation"]
            and original == slot.due_at
            and compare_digest(record["proof"], _stamp(original, proof, "confirmed", generation, version))
        )
        alias.is_active, alias.next_run_at = False, None
        sub.native_epoch = _active_epoch(original, proof, generation)
        sub.native_due_at, sub.native_timezone = original, slot.timezone_name
        sub.protected_handoff = {
            **record,
            "mode": "native",
            "proof": _stamp(original, proof, "native", generation),
        }
        await db.flush()
        await native._authority(db, sub)


@asynccontextmanager
async def _recorded_owner(db, tenant_id, subscription_id):
    """Read one recorded actor; require their current policy, not a service grant."""
    _enabled()
    uid = await db.scalar(select(DigestSubscription.creator_id).filter_by(tenant_id=tenant_id, id=subscription_id))
    _require(uid is not None)
    user = await db.scalar(select(User).filter_by(id=uid, is_active=True))
    _require(user is not None)
    with permission_scope(user):
        await prelock_owner(db, tenant_id)
        identity = await task_service._actor(db, ActionType.UPDATE, member_channel="web")
    with permission_scope(user, member_grants=workspace_grants(identity[2])):
        yield


async def _native_pair(db, tenant_id, subscription_id):
    await prelock_owner(db, tenant_id)
    sub, alias, proof, zone, identity, target = await custody._guarded_pair(db, tenant_id, subscription_id)
    record, origin = _check_record(sub, proof, "native")
    _require(sub.native_epoch == _active_epoch(origin, proof, record["generation"]))
    await native._authority(db, sub)
    return sub, alias, proof, zone, identity, target, record, origin


async def bind_native_worker(db, tenant_id, subscription_id):
    try:
        async with _recorded_owner(db, tenant_id, subscription_id):
            pair = await _native_pair(db, tenant_id, subscription_id)
        return pair[0]
    except PlannerUnavailable:
        raise PermissionError(HOLD) from None
    except DBAPIError as error:
        if not _lock_busy(error):
            raise
        raise PermissionError(HOLD) from None


async def tick_subscription(tenant_id, subscription_id, *, now):
    """Admit only the explicitly nominated, authorized cursor; no discovery."""
    stats = {"due": 0, "enqueued": 0, "failed": 0}
    from app.tasks.schedule_storage import delivery_paused

    if delivery_paused(subscriptions.JOB_TYPE) or not settings.DIGEST_PROTECTED_HANDOFF_ENABLED:
        return stats
    _require(type(subscription_id) is int and subscription_id > 0 and tenant_id == subscriptions._tenant())
    try:
        async with async_session_maker() as db, db.begin():
            async with _recorded_owner(db, tenant_id, subscription_id):
                sub, _, _, zone, identity, target, _, origin = await _native_pair(db, tenant_id, subscription_id)
                if sub.native_due_at > now:
                    return stats
                stats["due"] = 1
                # This first cohort supports only the two proved windows before reversal.
                second = DigestOccurrence(sub.period, zone, origin).next_due
                _require(sub.native_due_at in (origin, second))
                stats["enqueued"] = int(
                    await native._admit_locked(db, sub, now, protected_authority=(identity, target)) is not None
                )
    except (PermissionError, PlannerUnavailable):
        stats["failed"] = 1
    except DBAPIError as error:
        if not _lock_busy(error):
            raise
        stats["failed"] = 1
    return stats


async def reverse(subscription_id: int, *, generation: str, now: datetime) -> datetime:
    """Return one protected cursor to the old writer after exactly two confirmed windows."""
    _enabled()
    tenant_id = subscriptions._tenant()
    _require(type(subscription_id) is int and subscription_id > 0)
    now = custody._utc(now)
    async with async_session_maker() as db, db.begin():
        sub, alias, proof, zone, identity, target, record, origin = await _native_pair(db, tenant_id, subscription_id)
        _require(generation == record["generation"] and sub.native_due_at > now)
        for query in (
            select(Job.id).filter_by(tenant_id=tenant_id, agent_task_id=alias.id),
            select(DigestRun.id).filter_by(tenant_id=tenant_id, agent_task_id=alias.id),
        ):
            _require(await db.scalar(query.limit(1)) is None)
        scope = {"tenant_id": tenant_id, "subscription_id": sub.id}
        receipts = list(
            await db.scalars(
                select(DigestSubscriptionOccurrence)
                .filter_by(**scope)
                .order_by(DigestSubscriptionOccurrence.due_at)
                .limit(3)
                .with_for_update(nowait=True)
            )
        )
        batches = list(
            await db.scalars(
                select(DigestSubscriptionBatch)
                .filter_by(**scope)
                .order_by(DigestSubscriptionBatch.period_start)
                .limit(3)
                .with_for_update(nowait=True)
            )
        )
        actual = await custody._bounded_reversal_history(
            db, sub, receipts, batches, target, identity, expect_two_settled=True, now=now
        )
        _require(actual == origin)
        from app.services.digest import restored_subscriptions

        next_due = sub.native_due_at
        alias.payload = restored_subscriptions.marker_at_reversal(sub, next_due, zone, receipts, proof)
        sub.native_epoch = sub.native_due_at = sub.native_timezone = sub.native_last_job_id = None
        sub.protected_handoff = {
            **record,
            "mode": "restored",
            "proof": _stamp(origin, proof, "restored", generation),
        }
        alias.is_active, alias.next_run_at = True, next_due
        return next_due


async def is_native_job(db, tenant_id, job_id):
    row = (
        await db.execute(
            select(DigestSubscription.protected_handoff, DigestSubscription.native_epoch)
            .join(
                DigestSubscriptionOccurrence,
                (DigestSubscriptionOccurrence.tenant_id == DigestSubscription.tenant_id)
                & (DigestSubscriptionOccurrence.subscription_id == DigestSubscription.id),
            )
            .where(
                DigestSubscription.tenant_id == tenant_id,
                DigestSubscriptionOccurrence.job_id == job_id,
            )
        )
    ).one_or_none()
    return row is not None and (row[0] is not None or (isinstance(row[1], str) and row[1].startswith("p")))


def expects_legacy_restore(sub):
    # A malformed or changed record is never ordinary legacy authority.
    return sub.protected_handoff is not None and _mode(sub) not in {"confirmed", "cancelled"}


async def for_legacy_alias(db, tenant_id, alias_id):
    return await db.scalar(
        select(DigestSubscription)
        .filter_by(tenant_id=tenant_id, schedule_id=alias_id)
        .execution_options(populate_existing=True)
    )


async def lock_legacy_candidate(db, tenant_id, alias_id):
    """Authenticate before the legacy scheduler's workspace and alias locks."""
    sub = await for_legacy_alias(db, tenant_id, alias_id)
    if sub is None or not expects_legacy_restore(sub):
        return None
    try:
        async with db.begin_nested():
            async with _recorded_owner(db, tenant_id, sub.id):
                current, alias, proof, zone, _, _ = await custody._guarded_pair(db, tenant_id, sub.id)
                record, _ = _check_record(current, proof, "restored")
                _require(alias.id == alias_id and current.native_epoch is None and alias.is_active)
                return current.id, record["generation"], zone
    except PlannerUnavailable:
        raise PermissionError(HOLD) from None
    except DBAPIError as error:
        if not _lock_busy(error):
            raise
        raise PermissionError(HOLD) from None


def pause(sub):
    if sub.protected_handoff is not None:
        mode = "cancelled" if _mode(sub) in {"confirmed", "cancelled"} else "hold"
        value = sub.protected_handoff if isinstance(sub.protected_handoff, dict) else {}
        sub.protected_handoff = {**value, "mode": mode}


async def prelock_owner(db, tenant_id):
    """Never wait in the opposite order of an ordinary payer consent writer."""
    actor = get_current_user()
    _require(actor is not None)
    user = await db.scalar(
        select(User.id).filter_by(id=actor.id, is_active=True).with_for_update(read=True, nowait=True)
    )
    workspace = await db.scalar(select(Tenant.id).filter_by(id=tenant_id, is_active=True).with_for_update(nowait=True))
    _require(user == actor.id and workspace == tenant_id)


def _lock_busy(error):
    return getattr(error.orig, "sqlstate", None) == "55P03"
