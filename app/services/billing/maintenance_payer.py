"""Explicit, revocable authorizations for independent memory schedules."""

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import PersonalBillingAccount, Tenant, TenantUser, User, WorkspaceRole
from app.models.managers.personal_billing_manager import POLICY_VERSION
from app.models.scheduling.maintenance import MaintenanceConsent, MaintenanceSchedule
from app.types import ActionType

MEMORY_NAMES = ("hourly-learn", "weekly-reflect")


async def current_consent(db, schedule):
    return await db.scalar(
        select(MaintenanceConsent)
        .where(MaintenanceConsent.tenant_id == schedule.tenant_id, MaintenanceConsent.schedule_id == schedule.id)
        .order_by(MaintenanceConsent.id.desc())
        .limit(1)
    )


async def _eligible_account(db, tenant, user, *, lock=False):
    """Re-read active membership, account and edit rights, even on a retry."""
    query = (
        select(PersonalBillingAccount, WorkspaceRole.codename)
        .select_from(TenantUser)
        .join(WorkspaceRole, WorkspaceRole.id == TenantUser.role_id)
        .join(Tenant, Tenant.id == TenantUser.tenant_id)
        .join(User, User.id == TenantUser.user_id)
        .join(PersonalBillingAccount, PersonalBillingAccount.user_id == User.id)
        .where(
            Tenant.id == tenant,
            Tenant.is_active.is_(True),
            User.id == user,
            User.is_active.is_(True),
            TenantUser.channel == "web",
            TenantUser.is_active.is_(True),
            PersonalBillingAccount.is_active.is_(True),
            PersonalBillingAccount.configured_at.is_not(None),
            PersonalBillingAccount.policy_version == POLICY_VERSION,
        )
    )
    if lock:
        query = query.with_for_update(read=True, of=(PersonalBillingAccount, TenantUser, User, Tenant))
    row = (await db.execute(query)).one_or_none()
    return row[0] if row and ("agenttask", ActionType.UPDATE) in workspace_grants(row[1]) else None


async def eligible_payer(db, tenant, user):
    return await _eligible_account(db, tenant, user) is not None


def _review(schedule, actor, previous, account):
    """Snapshot only the action this member can take. Never expose another payer."""
    from app.tasks.maintenance import definition_hash

    active = previous is not None and not previous.revoked
    if active:
        if previous.payer_user_id != actor:
            return None
    elif not account or not schedule.enabled or schedule.definition_hash != definition_hash(schedule.name):
        return None
    return {
        "actor": actor,
        "tenant": schedule.tenant_id,
        "schedule": schedule.id,
        "name": schedule.name,
        "definition": schedule.definition_hash,
        "previous": previous.id if previous else None,
        "revoke": active,
        "limit": None if active else str(account.daily_limit_usd),
        "configured": None if active else account.configured_at.isoformat(),
    }


async def maintenance_reviews():
    actor = getattr(get_current_user(), "id", None)
    tenant = current_tenant_id()
    if not settings.PERSONAL_BILLING_ENABLED or is_bypass() or not actor or not tenant:
        return []
    async with async_session_maker() as db:
        schedules = await db.scalars(
            select(MaintenanceSchedule)
            .where(MaintenanceSchedule.tenant_id == tenant, MaintenanceSchedule.name.in_(MEMORY_NAMES))
            .order_by(MaintenanceSchedule.name)
        )
        account = await _eligible_account(db, tenant, actor)
        reviews = []
        for schedule in schedules:
            review = _review(schedule, actor, await current_consent(db, schedule), account)
            if review:
                reviews.append(review)
        return reviews


async def set_maintenance_consent(schedule_id: int, *, revoke: bool = False, expected: dict | None = None) -> int:
    """Only the authenticated payer may consent or revoke. Serialize against admission."""
    from app.tasks.maintenance import check_guards

    actor = getattr(get_current_user(), "id", None)
    tenant = current_tenant_id()
    if (
        is_bypass()
        or type(revoke) is not bool
        or any(type(v) is not int or v <= 0 for v in (actor, tenant, schedule_id))
    ):
        raise PermissionError("Explicit workspace, schedule and actor required")
    async with async_session_maker() as db, db.begin():
        await check_guards(db)
        schedule = await db.scalar(
            select(MaintenanceSchedule)
            .where(
                MaintenanceSchedule.tenant_id == tenant,
                MaintenanceSchedule.id == schedule_id,
                MaintenanceSchedule.name.in_(MEMORY_NAMES),
            )
            .with_for_update()
        )
        if schedule is None:
            raise PermissionError("Memory schedule unavailable")
        previous = await current_consent(db, schedule)
        if not revoke and not settings.PERSONAL_BILLING_ENABLED:
            raise PermissionError("Personal billing disabled")
        account = None if revoke else await _eligible_account(db, tenant, actor, lock=True)
        if expected is None and previous and previous.payer_user_id == actor and previous.revoked == revoke:
            if revoke or account:
                return previous.id
        review = _review(schedule, actor, previous, account)
        if not review or review["revoke"] != revoke or (expected is not None and expected != review):
            raise PermissionError("Maintenance consent unavailable or stale")
        consent = MaintenanceConsent(tenant_id=tenant, schedule_id=schedule.id, payer_user_id=actor, revoked=revoke)
        db.add(consent)
        await db.flush()
        return consent.id


async def maintenance_owner(db, schedule):
    if not settings.PERSONAL_BILLING_ENABLED:
        from app.services.billing.payer import resolve_scheduled_workspace_owner

        if schedule.last_consent_id is not None:
            return None
        try:
            owner = await resolve_scheduled_workspace_owner(tenant_id=schedule.tenant_id)
        except PermissionError:
            return None
        return owner.user_id if owner else None
    consent = await current_consent(db, schedule)
    if consent is None or consent.revoked or consent.id != schedule.last_consent_id:
        return None
    if await eligible_payer(db, schedule.tenant_id, consent.payer_user_id):
        return consent.payer_user_id
    return None
