"""Explicit, revocable authorizations for independent memory schedules."""

from sqlalchemy import select

from app.core.access_catalog import workspace_grants
from app.core.config import settings
from app.core.database import async_session_maker
from app.core.permissions import get_current_user
from app.core.tenant_context import current_tenant_id, is_bypass
from app.models import PersonalBillingAccount, Tenant, TenantUser, User, WorkspaceRole
from app.models.managers.personal_billing_manager import POLICY_VERSION
from app.models.scheduling.agent_task import MaintenanceConsent, MaintenanceSchedule
from app.types import ActionType

MEMORY_NAMES = ("hourly-learn", "weekly-reflect")


async def current_consent(db, schedule):
    return await db.scalar(
        select(MaintenanceConsent)
        .where(MaintenanceConsent.tenant_id == schedule.tenant_id, MaintenanceConsent.schedule_id == schedule.id)
        .order_by(MaintenanceConsent.id.desc())
        .limit(1)
    )


async def eligible_payer(db, tenant, user):
    """Re-read active membership, account and edit rights, even on a retry."""
    role = await db.scalar(
        select(WorkspaceRole.codename)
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
    return role is not None and ("agenttask", ActionType.UPDATE) in workspace_grants(role)


async def set_maintenance_consent(schedule_id: int, *, revoke: bool = False) -> int:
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
        if revoke:
            if previous is None or previous.payer_user_id != actor:
                raise PermissionError("Only the payer can revoke consent")
        elif not settings.PERSONAL_BILLING_ENABLED or not await eligible_payer(db, tenant, actor):
            raise PermissionError("Active personal payer and schedule edit rights required")
        if previous and previous.payer_user_id == actor and previous.revoked == revoke:
            return previous.id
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
