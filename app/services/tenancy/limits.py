"""Enforce the workspace's billing tier (`tenants.plan`).

Every quota in `Tenant.PLAN_LIMITS` is checked here, and every write path that
can consume one calls a function from this module. The point of the module is
that there is exactly one answer to "may this workspace add a fourth source?" —
a rule split across `owner.py`, `resolver.py` and an admin view is a rule that
some path forgets.

Two conventions, so callers stay short and messages stay useful:

* each `check_*` returns a **reason string** or `None`. `None` means allowed.
  A caller that blocks shows the string; that is why they are written in the
  user's language and name both the number and the plan, instead of a bare
  "limit reached" the reader cannot act on.
* checks run **inside** `tenant_scope(...)` where the caller is already scoped,
  because counting rows through a scoped manager is what keeps one workspace's
  total from counting another's.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from app.core.config import settings
from app.models.tenancy.tenant import Tenant

logger = logging.getLogger(__name__)

#: Quota key in `PLAN_LIMITS` -> how a user reads it. Used to build the message
#: so a key like "max_sources" never leaks into the UI.
_UNITS = {
    "max_sources": "источник",
    "max_channels": "канал доставки",
    "max_scenarios": "сценарий агента",
    "max_team_members": "участник команды",
    "max_tasks": "задачу по расписанию",
}

# Russian plurals are not derivable from the singular, and a limit message that
# says "1 источник" for a fifth source reads like a bug to the reader.
_FORMS = {
    "источник": ("источник", "источника", "источников"),
    "канал доставки": ("канал доставки", "канала доставки", "каналов доставки"),
    "сценарий агента": ("сценарий агента", "сценария агента", "сценариев агента"),
    "участник команды": ("участник команды", "участника команды", "участников команды"),
    "задачу по расписанию": ("задачу по расписанию", "задачи по расписанию", "задач по расписанию"),
}


def _plural(unit: str, count: int) -> str:
    """Pick the Russian form agreeing with `count`."""
    forms = _FORMS.get(unit, (unit, unit, unit))
    if count % 10 == 1 and count % 100 != 11:
        return forms[0]
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return forms[1]
    return forms[2]


def _over_limit(tenant: Any, key: str, current: int) -> Optional[str]:
    """The message for `current` already at the ceiling, else None."""
    ceiling = tenant.effective_limits().get(key)
    if ceiling is None or current < ceiling:
        return None
    unit = _UNITS.get(key, key)
    return (
        f"Тариф «{tenant.plan_label}»: максимум {int(ceiling)} {_plural(unit, int(ceiling))} "
        f"— уже {current}. Сменить тариф: /settings."
    )


# ═══════════════════════════════════════════════════════════════════════════
# sources
# ═══════════════════════════════════════════════════════════════════════════


async def check_source_limit(tenant: Any) -> Optional[str]:
    """May this workspace add one more source? Call before `Source.objects.create`.

    Deactivated rows still count: the user can bring one back, so ignoring them
    would let a workspace sit over its quota invisibly.
    """
    from app.models.collection.source import Source

    total = await Source.objects.count()
    reason = _over_limit(tenant, "max_sources", total)
    if reason is not None:
        logger.info("Source blocked for tenant %s on plan %s", getattr(tenant, "id", "?"), tenant.plan)
    return reason


# ═══════════════════════════════════════════════════════════════════════════
# channels
# ═══════════════════════════════════════════════════════════════════════════


async def check_channel_limit(tenant: Any) -> Optional[str]:
    """May this workspace bind one more delivery channel?

    Call before `TenantChannelManager.bind` creates a *new* binding. Rebinding a
    chat this workspace already owns is not a new channel and must not be
    refused — that is the idempotent path invite redemption and onboarding take.
    """
    from app.models.managers.tenant_manager import TenantChannelManager

    current = await TenantChannelManager().filter(tenant_id=tenant.id).count()
    reason = _over_limit(tenant, "max_channels", current)
    if reason is not None:
        logger.info("Channel blocked for tenant %s on plan %s", tenant.id, tenant.plan)
    return reason


# ═══════════════════════════════════════════════════════════════════════════
# scenarios
# ═══════════════════════════════════════════════════════════════════════════


async def check_scenario_limit(tenant: Any) -> Optional[str]:
    """May this workspace create one more agent scenario?"""
    from app.models.analysis.agent_scenario import AgentScenario

    total = await AgentScenario.objects.count()
    reason = _over_limit(tenant, "max_scenarios", total)
    if reason is not None:
        logger.info("Scenario blocked for tenant %s on plan %s", tenant.id, tenant.plan)
    return reason


# ═══════════════════════════════════════════════════════════════════════════
# team members
# ═══════════════════════════════════════════════════════════════════════════


async def check_member_limit(tenant: Any) -> Optional[str]:
    """May this workspace add one more member?

    Counts web memberships only: `tenant_users` also holds messenger identities
    bound by invite redemption, and charging a plan for the same person reaching
    the workspace through two surfaces would make the number unreadable.

    Two ceilings apply and the tighter one wins: the deployment-wide
    `MAX_WORKSPACE_MEMBERS` (a pilot guard the operator sets in the environment)
    and the workspace's tier limit.
    """
    from app.models.managers.tenant_manager import TenantUserManager

    current = len(await TenantUserManager().web_memberships_for_tenant(tenant.id))
    deployment_ceiling = settings.MAX_WORKSPACE_MEMBERS
    if deployment_ceiling is not None and current >= deployment_ceiling:
        logger.info("Member blocked for tenant %s by deployment ceiling %s", tenant.id, deployment_ceiling)
        return (
            f"На платформе сейчас не более {int(deployment_ceiling)} "
            f"{_plural('участник команды', int(deployment_ceiling))} в workspace — уже {current}."
        )
    reason = _over_limit(tenant, "max_team_members", current)
    if reason is not None:
        logger.info("Member blocked for tenant %s on plan %s", tenant.id, tenant.plan)
    return reason


# ═══════════════════════════════════════════════════════════════════════════
# scheduled tasks
# ═══════════════════════════════════════════════════════════════════════════


def _require_schedule_workspace(tenant_id: int) -> None:
    from app.core.tenant_context import TenantContextError, current_tenant_id, is_bypass

    selected = current_tenant_id()
    if (
        type(tenant_id) is not int
        or not 0 < tenant_id <= 2_147_483_647
        or type(selected) is not int
        or selected != tenant_id
        or is_bypass()
    ):
        raise TenantContextError("Schedule usage requires the owning workspace")


def _recurring_user_schedule_count(table, tenant_id: int):
    """Build the intact-store count for the same statement snapshot as native slots."""
    from sqlalchemy import and_, func, or_, select
    from sqlalchemy.dialects.postgresql import JSONB

    from app.services.collection.source_deletion import schedule_source_dependency
    from app.tasks.bootstrap import DEFAULT_TASKS, RETIRED_SOURCE_DEFAULTS

    schedule = table.c
    # A user-provided name alone cannot exempt a custom schedule.
    default = or_(
        *(
            and_(
                schedule.name == name,
                schedule.job_type == job,
                schedule.cron_expr == cron,
                schedule.payload.cast(JSONB) == payload,
            )
            for name, (cron, job, payload) in (DEFAULT_TASKS | RETIRED_SOURCE_DEFAULTS).items()
        )
    )
    system = and_(
        default,
        schedule.agent_scenario_id.is_(None),
        schedule.trigger_type.is_(None),
        schedule.action_type.is_(None),
        schedule.launch_key.is_(None),
        schedule.launch_job_id.is_(None),
        schedule.launch_fingerprint.is_(None),
        schedule.cooldown_seconds.is_(None),
        schedule.rate_limit_per_hour.is_(None),
        or_(schedule.trigger_config.is_(None), schedule.trigger_config.cast(JSONB).in_([{}, JSONB.NULL])),
        ~schedule_source_dependency(table, schedule.id),
        ~schedule.dry_run,
    )
    return (
        select(func.count(schedule.id))
        .where(schedule.tenant_id == tenant_id, schedule.is_active, schedule.cron_expr != "@once", ~system)
        .scalar_subquery()
    )


async def enabled_schedule_count(tenant_id: int, *, session=None) -> int:
    """Count enabled user schedules, including subscriptions on either side of handoff."""
    from sqlalchemy import func, select

    from app.core.database import async_session_maker
    from app.models.managers.job_manager import JobManager
    from app.models.notifications.digest_subscription import DigestSubscription
    from app.models.notifications.morning_brief import MorningBriefSettings
    from app.models.planner import TaskTrigger

    _require_schedule_workspace(tenant_id)
    if session is None:
        async with async_session_maker() as db:
            return await enabled_schedule_count(tenant_id, session=db)

    def count(model, *conditions):
        return (
            select(func.count()).select_from(model).where(model.tenant_id == tenant_id, *conditions).scalar_subquery()
        )

    # Handoffs disable the alias in the same transaction that enables the
    # native cursor. One statement keeps all counts on the same snapshot.
    total = (
        count(TaskTrigger, TaskTrigger.enabled)
        + count(MorningBriefSettings, MorningBriefSettings.enabled)
        + count(DigestSubscription, DigestSubscription.is_active, DigestSubscription.native_epoch.is_not(None))
    )
    table = await JobManager._history_table(session, tenant_id)
    if table is not None:
        total += _recurring_user_schedule_count(table, tenant_id)
    return await session.scalar(select(total))


async def require_schedule_capacity(session, tenant_id: int) -> None:
    """Called only for a net new activation under the existing workspace write lock."""
    from app.services.execution_plan_contracts import ExecutionPlanError

    _require_schedule_workspace(tenant_id)
    if settings.USER_SERVICE_PLANS_ENABLED:
        from app.services.tenancy.service_plan_policy import load_workspace_policy

        policy = await load_workspace_policy(session, tenant_id)
        ceiling = policy.policy.resource_limits["max_tasks"]
    else:
        tenant = await session.get(Tenant, tenant_id, populate_existing=True)
        if tenant is None or not tenant.is_active:
            raise PermissionError("workspace_inactive")
        ceiling = tenant.effective_limits()["max_tasks"]
    if ceiling is not None and await enabled_schedule_count(tenant_id, session=session) >= ceiling:
        raise ExecutionPlanError("workspace_task_limit")


async def check_task_limit(tenant: Any) -> Optional[str]:
    """May this workspace enable one more scheduled task?"""
    total = await enabled_schedule_count(tenant.id)
    reason = _over_limit(tenant, "max_tasks", total)
    if reason is not None:
        logger.info("Task blocked for tenant %s on plan %s", tenant.id, tenant.plan)
    return reason


# ═══════════════════════════════════════════════════════════════════════════
# features (a flag, not a quota — nothing to count)
# ═══════════════════════════════════════════════════════════════════════════


def check_feature(tenant: Any, feature: str, *, what: str) -> Optional[str]:
    """A plan boolean rendered as a message, or None when the tier includes it."""
    if tenant.has_feature(feature):
        return None
    return f"Функция «{what}» доступна на тарифах Pro и Business. " f"Текущий тариф: «{tenant.plan_label}»."


def check_daily_cost(tenant: Any, spent: float) -> Optional[str]:
    """Whether the workspace has room for another LLM call today (UTC day)."""
    limit = tenant.effective_limits().get("daily_cost_limit")
    if not limit or spent < limit:
        return None
    return f"Дневной лимит LLM исчерпан (${spent:.2f} из ${limit:.2f}). Тариф «{tenant.plan_label}»."


def check_model_type(tenant: Any, model_type: str) -> Optional[str]:
    """Whether this tier may route calls to a model of that type."""
    if tenant.allows_model_type(model_type):
        return None
    return f"Тип моделей «{model_type}» недоступен на тарифе «{tenant.plan_label}» " f"(только text)."


# ═══════════════════════════════════════════════════════════════════════════
# plan changes
# ═══════════════════════════════════════════════════════════════════════════


async def plan_overage(tenant_id: int, plan: str) -> list[str]:
    """What a workspace would exceed by moving to `plan`, in plain words.

    A downgrade is *allowed* to leave a workspace over its new ceiling: refusing
    the change would trap a customer who has to downgrade precisely because they
    are over budget. So the answer is not "yes/no" but "delete these first",
    which the admin shows before saving.
    """
    from app.core.tenant_context import tenant_scope
    from app.models.analysis.agent_scenario import AgentScenario
    from app.models.collection.source import Source
    from app.models.managers.tenant_manager import TenantChannelManager, TenantUserManager, tenants

    tenant = await tenants.get(id=tenant_id)
    if tenant is None:
        return []

    # Scope the counts to the workspace being moved. Without this a superuser
    # who is *viewing* one workspace while changing another's would get the
    # active scope's numbers reported against the target.
    with tenant_scope(tenant_id):
        counts = {
            "max_sources": await Source.objects.count(),
            "max_channels": await TenantChannelManager().count(),
            "max_scenarios": await AgentScenario.objects.count(),
            "max_team_members": len(await TenantUserManager().web_memberships_for_tenant(tenant_id)),
            "max_tasks": await enabled_schedule_count(tenant_id),
        }

    # Preview against the target plan, so the numbers come from the same
    # `effective_limits()` the runtime will use once the change is saved.
    tenant.plan = Tenant.normalize_plan(plan)

    over: list[str] = []
    for key, current in counts.items():
        ceiling = tenant.effective_limits().get(key)
        if ceiling is not None and current > ceiling:
            unit = _plural(_UNITS.get(key, key), int(ceiling))
            over.append(f"{current} {_plural(_UNITS.get(key, key), current)} при максимуме {int(ceiling)} {unit}")
    return over
