"""Unrouted owner confirmation for one protected scheduled digest handoff."""

from datetime import datetime
from hmac import compare_digest
from secrets import token_hex

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import literal_column, select

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import AgentTask, DigestRun, DigestSubscriptionBatch, Job
from app.models.notifications.digest_subscription import DigestSubscriptionOccurrence
from app.services.digest import native_custody as custody
from app.services.digest import subscriptions
from app.services.digest.subscription_occurrence import DigestOccurrence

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
    return custody._epoch(settings.SECRET_KEY, due, ("protected-digest-confirmation-v1", *parts, *proof))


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


async def _reviewable(db, workspace_id, subscription_id, now):
    sub, alias, proof, zone, _, _ = await custody._guarded_pair(db, workspace_id, subscription_id)
    _require(
        sub.protected_handoff is None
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
