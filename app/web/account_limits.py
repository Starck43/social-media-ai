"""Read-only account projections. The viewer's workspace may have a different sponsor."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal

logger = logging.getLogger(__name__)


def _number(value: int | None) -> str:
    return "без ограничения" if value is None else f"{value:,}".replace(",", "\u202f")


def _usd(value) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",")


async def _plan(viewer_id: int, *, details: bool, metering: bool) -> dict:
    from sqlalchemy import func, select

    from app.core.database import async_session_maker
    from app.models import LLMDispatchReservationState as State
    from app.models import LLMTokenAllowanceCycle as Cycle
    from app.models import LLMTokenAllowanceReservation as Reservation
    from app.services.ai.atomic_admission import TOKEN_ALLOWANCE_POOL, TOKEN_CYCLE
    from app.services.tenancy.service_plan_policy import _holder_policy

    now = datetime.now(timezone.utc)
    async with async_session_maker() as session:
        # Use the same validation of active assignment, expiry and policy as admission.
        _, policy = await _holder_policy(session, viewer_id, now=now, lock_holder=False)
        result = {"name": policy.resource_limits["label"]}
        if policy.owned_workspace_limit_configured:
            result["workspaces"] = _number(policy.max_owned_workspaces)
        tokens = policy.token_policy
        if not metering or tokens is None or tokens.unit != "token":
            return result
        result.update(limit=_number(tokens.token_limit), days=TOKEN_CYCLE.days)
        cycle = await session.scalar(
            select(Cycle)
            .where(
                Cycle.plan_holder_user_id == viewer_id,
                Cycle.allowance_pool == TOKEN_ALLOWANCE_POOL,
                Cycle.cycle_started_at <= now,
                Cycle.cycle_ends_at > now,
            )
            .order_by(Cycle.cycle_started_at.desc())
            .limit(1)
        )
        if cycle is None:
            return result
        result.update(
            used=_number(cycle.consumed_tokens),
            reserved=_number(cycle.reserved_tokens),
            until=cycle.cycle_ends_at.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M"),
        )
        if details:
            # The pool can include other actors. Never disclose their model choices.
            usage = func.sum(State.actual_tokens)
            rows = await session.execute(
                select(Reservation.model_id, usage)
                .join(State, State.dispatch_id == Reservation.dispatch_id)
                .where(
                    Reservation.cycle_id == cycle.id,
                    Reservation.plan_holder_user_id == viewer_id,
                    Reservation.actor_user_id == viewer_id,
                    State.status == "settled",
                    State.actual_tokens.is_not(None),
                )
                .group_by(Reservation.model_id)
                .order_by(usage.desc(), Reservation.model_id)
            )
            result["models"] = [(model, _number(int(count))) for model, count in rows]
        return result


async def _budget(viewer_id: int) -> dict | None:
    from app.services.billing import current_personal_account, current_personal_spend_summary

    account = await current_personal_account()
    if not account or account.user_id != viewer_id or not account.is_active or not account.configured_at:
        return None
    if account.daily_limit_usd is None:
        return None
    spend = await current_personal_spend_summary()
    return {
        "limit": _usd(account.daily_limit_usd) if account.daily_limit_usd else "без ограничения",
        "used": _usd(spend["settled_usd"]),
        "reserved": _usd(spend["reserved_usd"]),
        "complete": spend["complete"],
    }


async def account_limits(viewer_id: int, *, details: bool) -> dict:
    from app.core.config import settings

    data = {}
    if settings.USER_SERVICE_PLANS_ENABLED:
        try:
            data["plan"] = await _plan(viewer_id, details=details, metering=settings.LLM_DISPATCH_SEAM_ENABLED)
        except Exception:  # A missing assignment or a failed read never implies an unlimited plan.
            logger.info("account_plan_unavailable")
    if settings.PERSONAL_BILLING_ENABLED:
        try:
            data["budget"] = await _budget(viewer_id)
        except Exception:
            logger.warning("account_budget_unavailable")
    return data


def menu_summary(data: dict) -> str:
    plan, budget = data.get("plan"), data.get("budget")
    if plan and "used" in plan:
        return f"{plan['name']} · Токены за цикл: {plan['used']} / {plan['limit']}"
    if budget:
        suffix = "" if budget["complete"] else " · данные неполные"
        return f"Списано за сутки (UTC): {budget['used']} / {budget['limit']} USD{suffix}"
    if plan and "limit" in plan:
        return f"{plan['name']} · Токены за {plan['days']} дней: {plan['limit']}"
    return plan["name"] if plan else "Личные лимиты недоступны"
