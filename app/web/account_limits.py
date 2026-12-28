"""Read-only account projections. The viewer's workspace may have a different sponsor."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

logger = logging.getLogger(__name__)


def _number(value: int | None) -> str:
    return "без ограничения" if value is None else f"{value:,}".replace(",", "\u202f")


def _usd(value) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def _balance(limit: int | None, used: int, reserved: int) -> dict:
    from app.services.ai.plan_credits import format_credits

    result = {"used": format_credits(used), "reserved": format_credits(reserved)}
    if limit is None:
        return {**result, "limit": "без ограничения", "remaining": "без ограничения"}
    occupied = used + reserved
    result.update(limit=format_credits(limit), remaining=format_credits(max(0, limit - occupied)))
    if limit:
        result.update(progress=min(occupied, limit), maximum=limit)
    if limit == 0:
        result["warning"] = "Тариф не включает ИИ-кредиты."
    elif occupied >= limit:
        result["warning"] = "Лимит исчерпан. Дождитесь обновления или выберите личный ключ."
    elif occupied * 100 >= limit * 95:
        result["warning"] = "Осталось не более 5%. Учитывайте резерв при выборе модели."
    return result


async def _plan(viewer_id: int, *, details: bool, metering: bool, tenant_id: int | None = None) -> dict:
    from sqlalchemy import func, select

    from app.core.database import async_session_maker
    from app.models import LLMDispatchReservationState as State
    from app.models import LLMTokenAllowanceCycle as Cycle
    from app.models import LLMTokenAllowanceReservation as Reservation
    from app.services.ai.atomic_admission import TOKEN_ALLOWANCE_POOL, TOKEN_CYCLE
    from app.services.ai.plan_credits import format_credits

    now = datetime.now(timezone.utc)
    async with async_session_maker() as session:
        # Use the same validation of active assignment, expiry and policy as admission.
        if tenant_id is None:
            from app.services.tenancy.service_plan_policy import _holder_policy

            _, policy = await _holder_policy(session, viewer_id, now=now, lock_holder=False)
        else:
            from app.services.tenancy.service_plan_policy import resolve_holder_context

            context = await resolve_holder_context(session, tenant_id, viewer_id, now=now)
            if context.plan_holder_user_id != viewer_id:
                return {}
            policy = context.policy
        result = {"name": policy.resource_limits["label"]}
        if policy.owned_workspace_limit_configured:
            result["workspaces"] = _number(policy.max_owned_workspaces)
        if details and policy.search is not None:
            from app.models.tenancy.service_plan import SearchDailyUsage

            # This is the holder's entire UTC pool. Never expose per-task keys or
            # describe unresolved admissions as confirmed consumption.
            day = await session.get(SearchDailyUsage, (viewer_id, now.date()))
            usage = day.usage if day else {}
            occupied = usage.get("total", {}).get("scanned", 0)
            settled = usage.get("settled", {}).get("total", {}).get("scanned", 0)
            result["search"] = {
                "used": settled,
                "reserved": occupied - settled,
                "limit": policy.search.daily["scanned"],
                "reset_at": now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
            }
        tokens = policy.token_policy
        if not metering or tokens is None or tokens.unit != "token":
            return result
        result["days"] = TOKEN_CYCLE.days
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
            return {**result, **_balance(tokens.token_limit, 0, 0)}
        result.update(_balance(tokens.token_limit, cycle.consumed_tokens, cycle.reserved_tokens))
        result["until"] = cycle.cycle_ends_at.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M")
        if details:
            # The pool can include other actors. Never disclose their model choices.
            usage = func.sum(State.actual_tokens * Reservation.credit_rate)
            rows = await session.execute(
                select(Reservation.model_id, Reservation.credit_rate, usage)
                .join(State, State.dispatch_id == Reservation.dispatch_id)
                .where(
                    Reservation.cycle_id == cycle.id,
                    Reservation.funding_class == "platform",
                    Reservation.plan_holder_user_id == viewer_id,
                    Reservation.actor_user_id == viewer_id,
                    State.status.in_(("settled", "unresolved")),
                    State.actual_tokens.is_not(None),
                )
                .group_by(Reservation.model_id, Reservation.credit_rate)
                .order_by(usage.desc(), Reservation.model_id, Reservation.credit_rate)
            )
            result["models"] = [(f"{model} · ×{rate}", format_credits(int(count))) for model, rate, count in rows]
        return result


async def _provider_usage(viewer_id: int, tenant_id: int, *, metering: bool) -> dict:
    """Confirmed provider tokens on the viewer's keys, never prices or a provider balance."""
    from sqlalchemy import func, select

    from app.core.database import async_session_maker
    from app.models import LLMAttempt
    from app.models import LLMDispatchReservationState as State
    from app.models import LLMModel, LLMProvider
    from app.models import LLMTokenAllowanceReservation as Reservation

    since = datetime.now(timezone.utc) - timedelta(days=30)
    # Confirmed tokens can arrive before the USD settlement. Never count an unknown hold.
    if metering:
        statement = (
            select(Reservation.model_row_id, Reservation.model_id, func.sum(State.actual_tokens))
            .join(State, State.dispatch_id == Reservation.dispatch_id)
            .where(
                Reservation.tenant_id == tenant_id,
                Reservation.actor_user_id == viewer_id,
                Reservation.plan_holder_user_id == viewer_id,
                Reservation.funding_class == "personal",
                Reservation.created_at >= since,
                State.status.in_(("settled", "unresolved")),
                State.actual_tokens.is_not(None),
            )
            .group_by(Reservation.model_row_id, Reservation.model_id)
        )
    else:
        # The pre-seam journal has no actor field. Require the model and provider
        # to belong to this viewer and scope the aggregate to the active workspace.
        statement = (
            select(LLMModel.id, LLMModel.model_id, func.sum(LLMAttempt.prompt_tokens + LLMAttempt.completion_tokens))
            .select_from(LLMAttempt)
            .join(LLMModel, LLMModel.id == LLMAttempt.llm_model_row_id)
            .join(LLMProvider, LLMProvider.id == LLMModel.provider_id)
            .where(
                LLMAttempt.tenant_id == tenant_id,
                LLMAttempt.created_at >= since,
                LLMAttempt.model_id == LLMModel.model_id,
                LLMAttempt.provider_name == LLMProvider.name,
                LLMModel.owner_user_id == viewer_id,
                LLMProvider.owner_user_id == viewer_id,
                LLMAttempt.prompt_tokens.is_not(None),
                LLMAttempt.completion_tokens.is_not(None),
            )
            .group_by(LLMModel.id, LLMModel.model_id)
        )
    try:
        async with async_session_maker() as session:
            rows = await session.execute(statement)
            return {(key, model): _number(int(count)) for key, model, count in rows}
    except Exception:
        logger.info("personal_provider_usage_unavailable")
        return {}


async def picker_limits(request, models: list[dict]) -> dict:
    """One snapshot for the whole picker, including any client-side model changes."""
    if not models:
        return {}
    from app.core.config import settings
    from app.services.ai.plan_credits import EFFORT_RATES

    enabled = settings.USER_SERVICE_PLANS_ENABLED and settings.LLM_DISPATCH_SEAM_ENABLED
    result = {"enabled": enabled, "rates": dict(EFFORT_RATES)}
    tenant_id = getattr(request.state, "tenant_id", None)
    if not tenant_id:
        return result
    from .settings import _workspace_access

    if not _workspace_access(request, tenant_id):
        return result
    viewer_id = request.state.web_user.id
    if enabled and any(model.get("source") in ("plan", "platform") for model in models):
        try:
            result["plan"] = await _plan(viewer_id, details=False, metering=True, tenant_id=tenant_id)
        except Exception:
            logger.info("picker_plan_unavailable")
    if any(model.get("source") == "personal" for model in models):
        usage = await _provider_usage(viewer_id, tenant_id, metering=settings.LLM_DISPATCH_SEAM_ENABLED)
        result["personal"] = {
            model["id"]: usage.get((model["id"], model["model_id"]))
            for model in models
            if model.get("source") == "personal"
        }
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


async def account_limits(viewer_id: int, *, details: bool, tenant_id: int | None = None) -> dict:
    from app.core.config import settings

    data = {"enabled": settings.USER_SERVICE_PLANS_ENABLED and settings.LLM_DISPATCH_SEAM_ENABLED}
    if details and tenant_id:
        usage = await _provider_usage(viewer_id, tenant_id, metering=settings.LLM_DISPATCH_SEAM_ENABLED)
        data["personal"] = [(model, count) for (_, model), count in usage.items()]
    if settings.USER_SERVICE_PLANS_ENABLED:
        from app.services.tenancy.service_plan_policy import ServicePlanPolicyError

        data["plan_status"] = "unavailable"
        try:
            data["plan"] = await _plan(viewer_id, details=details, metering=settings.LLM_DISPATCH_SEAM_ENABLED)
            if data["plan"]:
                data["plan_status"] = "active"
        except ServicePlanPolicyError as error:
            data["plan_status"] = {
                "missing_plan": "unassigned",
                "plan_inactive": "inactive",
                "plan_expired": "expired",
            }.get(error.reason, "unavailable")
            if data["plan_status"] == "unavailable":
                logger.info("account_plan_unavailable")
        except Exception:  # A failed read never implies an unlimited or active plan.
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
        return f"{plan['name']} · ИИ-кредиты {plan['used']} / {plan['limit']} · в резерве {plan['reserved']}"
    if budget:
        suffix = "" if budget["complete"] else " · данные неполные"
        return f"Списано за сутки (UTC): {budget['used']} / {budget['limit']} USD{suffix}"
    if plan and "limit" in plan:
        return f"{plan['name']} · ИИ-кредиты за {plan['days']} дней: {plan['limit']}"
    return plan["name"] if plan else "Личные лимиты недоступны"
