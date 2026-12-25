"""Unrouted owner-confirmed custody for one signed Inbox schedule."""

from datetime import datetime
from hmac import compare_digest, digest
from json import dumps

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.database import async_session_maker
from app.models import User
from app.models.billing.billing import PersonalBillingAccount, TaskBillingPayer
from app.models.managers.personal_billing_manager import POLICY_VERSION, PersonalBillingUnavailable
from app.services.billing.payer import resolve_scheduled_task_payer
from app.services.social import brief_writer
from app.services.tenancy.plan_catalog import CATALOG_VERSION, PLAN_CATALOG

HOLD = "protected_brief_handoff_requires_review"
MAX_CONFIRM_AGE = 300


class ProtectedBriefHeld(PermissionError):
    """A protected cursor is not authorized to advance."""


def require(value):
    if not value:
        raise ProtectedBriefHeld(HOLD)


def enabled():
    require(
        settings.BRIEF_PROTECTED_HANDOFF_ENABLED
        and settings.NATIVE_MORNING_BRIEF_ENABLED
        and settings.PERSONAL_BILLING_ENABLED
        and not settings.USER_SERVICE_PLANS_ENABLED
    )


def bound(value):
    # Existing fixture definitions are 64 lowercase SHA-256 hex characters.
    # "p" is outside that alphabet, even for a malformed protected record.
    return isinstance(value, str) and value.startswith("p")


def busy(error):
    return getattr(error.orig, "sqlstate", None) == "55P03"


def _utc(value):
    require(isinstance(value, datetime) and value.utcoffset() is not None)
    return value.astimezone(brief_writer.legacy.UTC).isoformat()


def _stamp(purpose, *fields):
    message = dumps(["protected-inbox-writer-v1", purpose, *fields], separators=(",", ":"))
    return digest(settings.SECRET_KEY.encode(), message.encode(), "sha256").hex()


def definition(task, selected, proof):
    return (
        "p"
        + _stamp(
            "enrolled",
            proof,
            task.tenant_id,
            task.id,
            task.name,
            brief_writer._hash(task),
            selected.user_id,
            selected.settings_id,
            selected.settings_revision,
            _utc(selected.original_due_at),
            selected.legacy_predecessor_job_id,
        )[:63]
    )


def valid_definition(task, selected, proof):
    value = selected.definition_hash
    return (
        bound(value)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value[1:])
        and compare_digest(value, definition(task, selected, proof))
    )


async def authority(db, task, schedule, *, recipient=None):
    """Resolve exact current first-cohort owner, membership, payer and plan under the workspace lock."""
    from app.services.collection.source_deletion import schedule_selection_status
    from app.services.social.native_morning_brief import _recipient

    enabled()
    if recipient is None:
        recipient = await db.scalar(
            select(User)
            .filter_by(id=schedule.user_id, is_active=True)
            .with_for_update(read=True, nowait=True)
            .execution_options(populate_existing=True)
        )
    workspace, member, role, grants = await _recipient(db, schedule, recipient, nowait=True)
    require(
        str(role.codename) == "owner"
        and workspace.plan_holder_user_id == schedule.user_id
        and workspace.plan in PLAN_CATALOG
        and (workspace.plan_expires_at is None or workspace.plan_expires_at > datetime.now(brief_writer.legacy.UTC))
        and schedule.channel == "inbox"
        and schedule.notify_confirmed is True
    )
    consent = await db.scalar(
        select(TaskBillingPayer)
        .filter_by(tenant_id=task.tenant_id, agent_task_id=task.id)
        .order_by(TaskBillingPayer.consent_version.desc())
        .limit(1)
        .with_for_update(read=True, nowait=True)
        .execution_options(populate_existing=True)
    )
    account = await db.scalar(
        select(PersonalBillingAccount)
        .filter_by(user_id=schedule.user_id, is_active=True, policy_version=POLICY_VERSION)
        .with_for_update(read=True, nowait=True)
        .execution_options(populate_existing=True)
    )
    require(
        consent is not None
        and consent.payer_user_id == consent.consented_by_user_id == schedule.user_id
        and account is not None
        and account.configured_at is not None
        and account.daily_limit_usd is not None
    )
    try:
        payer = await resolve_scheduled_task_payer(task_id=task.id, tenant_id=task.tenant_id)
    except (PermissionError, PersonalBillingUnavailable):
        raise ProtectedBriefHeld(HOLD) from None
    require(payer.id == account.id and payer.user_id == schedule.user_id)
    # The exact alias is locked in this workspace. No source link, including
    # a dangling or inactive one, may be silently excluded from the check.
    require(await schedule_selection_status(db, task.id, ()) == "available")
    return (
        member.id,
        _utc(member.updated_at),
        role.id,
        _utc(role.updated_at),
        sorted((model, action.db_value) for model, action in grants),
        workspace.plan_holder_user_id,
        workspace.plan,
        CATALOG_VERSION,
        _utc(workspace.plan_expires_at) if workspace.plan_expires_at is not None else None,
        consent.id,
        consent.consent_version,
        account.id,
        account.policy_version,
        _utc(account.updated_at),
        _utc(account.configured_at),
        str(account.daily_limit_usd),
    )


def _signer():
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="protected-brief-owner-confirmation-v1")


def _confirmation_stamp(task, schedule, expected_due, prior, proof, version):
    return _stamp(
        "review",
        task.tenant_id,
        schedule.user_id,
        task.id,
        brief_writer._hash(task),
        version,
        _utc(expected_due),
        prior.id if prior is not None else None,
        proof,
    )


def _check_confirmation(confirmation, stamp):
    require(isinstance(confirmation, str) and 0 < len(confirmation) <= 1024)
    try:
        data = _signer().loads(confirmation, max_age=MAX_CONFIRM_AGE)
    except BadData:
        raise ProtectedBriefHeld(HOLD) from None
    require(isinstance(data, str) and data.isascii() and compare_digest(data, stamp))


async def _reviewable(db, tenant, user_id, alias_id, expected_due, now):
    from app.services.social.native_morning_brief import _admission_fence

    recipient = await _admission_fence(db, tenant, user_id, protected=True)
    require(await brief_writer.get_writer(db, tenant, user_id, alias_id=alias_id) is None)
    require(not await brief_writer._slots(db, tenant, user_id))
    task, schedule, prior, version = await brief_writer._enrollment_alias(
        db, tenant, user_id, expected_due, protected=True
    )
    require(task.id == alias_id)
    proof = await authority(db, task, schedule, recipient=recipient)
    await brief_writer._switch_history(db, task, schedule, prior, expected_due, expected_due, now, protected=True)
    require(isinstance(version, str))
    return task, schedule, prior, proof, _confirmation_stamp(task, schedule, expected_due, prior, proof, version)


async def review(user_id: int, alias_id: int, *, expected_due: datetime, now: datetime) -> dict:
    """Read one confirmed recipient's future signed decision; no authority persisted."""
    tenant = brief_writer._switch_actor(user_id, expected_due, now)
    enabled()
    require(type(alias_id) is int and alias_id > 0)
    try:
        async with async_session_maker() as db, db.begin():
            *_, stamp = await _reviewable(db, tenant, user_id, alias_id, expected_due, now)
            return {"alias_id": alias_id, "due_at": expected_due, "confirmation": _signer().dumps(stamp)}
    except DBAPIError as error:
        if not busy(error):
            raise
        raise ProtectedBriefHeld(HOLD) from None


async def transfer(user_id: int, alias_id: int, *, expected_due: datetime, now: datetime, confirmation: str) -> int:
    """Consume the same owner's short-lived confirmation and record a permanent writer tombstone."""
    tenant = brief_writer._switch_actor(user_id, expected_due, now)
    enabled()
    require(type(alias_id) is int and alias_id > 0)
    try:
        async with async_session_maker() as db, db.begin():
            task, schedule, prior, proof, stamp = await _reviewable(db, tenant, user_id, alias_id, expected_due, now)
            _check_confirmation(confirmation, stamp)
            row = await brief_writer._enroll(db, task, schedule, prior, expected_due, proof=proof)
            return await brief_writer._commit_switch(db, task, row)
    except DBAPIError as error:
        if not busy(error):
            raise
        raise ProtectedBriefHeld(HOLD) from None


async def tick_settings(tenant_id: int, settings_id: int, observed_due: datetime, *, now: datetime) -> int | None:
    """Nominate one cursor; lookup alone never authorizes a Job."""
    from app.services.social.native_morning_brief import _tenant, admit_due

    if not settings.BRIEF_PROTECTED_HANDOFF_ENABLED:
        return None
    enabled()
    require(type(tenant_id) is int and tenant_id == _tenant())
    _utc(observed_due)
    _utc(now)
    try:
        return await admit_due(settings_id, observed_due, now=now, _protected_tick=True)
    except DBAPIError as error:
        if not busy(error):
            raise
        raise ProtectedBriefHeld(HOLD) from None


async def reverse(user_id: int, *, expected_due: datetime, now: datetime) -> int:
    """Return the exact remaining cursor after two settled native windows."""
    tenant = brief_writer._switch_actor(user_id, expected_due, now)
    enabled()
    return await brief_writer._reverse_protected(tenant, user_id, expected_due, now)
