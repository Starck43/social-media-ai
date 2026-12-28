"""Managed-plan accounting. One counter unit is one thousandth of an AI credit."""

from types import MappingProxyType

CREDIT_SCALE = 1_000
EFFORT_RATES = MappingProxyType(
    {"none": 1, "instant": 1, "minimal": 1, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}
)
_MAX_COUNTER = (1 << 63) - 1


def effort_rate(effort: str | None) -> int:
    if effort is None or effort == "":
        return 1
    if not isinstance(effort, str) or effort not in EFFORT_RATES:
        raise ValueError("Unknown reasoning effort")
    return EFFORT_RATES[effort]


def weighted_tokens(tokens: int, rate: int) -> int:
    """Use the admission snapshot, even if the model's current rate has changed."""
    if type(rate) is not int or rate < 1 or type(tokens) is not int or not 0 <= tokens <= _MAX_COUNTER // rate:
        raise ValueError("Invalid plan credit amount")
    return tokens * rate


def format_credits(milli: int) -> str:
    if type(milli) is not int or milli < 0:
        raise ValueError("Invalid plan credit balance")
    whole, fraction = divmod(milli, CREDIT_SCALE)
    label = f"{whole:,}".replace(",", "\u202f")
    return label + (f",{fraction:03d}".rstrip("0") if fraction else "")


async def notify_managed_usage(cycle_id: int) -> None:
    """Recheck current entitlement after commit. Alerts cannot undo a provider settlement."""
    import logging
    from datetime import datetime, timezone

    from sqlalchemy import select, text

    from app.core.config import settings
    from app.core.database import async_session_maker
    from app.models import LLMTokenAllowanceCycle as Cycle
    from app.services.ai.atomic_admission import TOKEN_ALLOWANCE_POOL
    from app.services.tenancy.service_plan_policy import ServicePlanPolicyError, _holder_policy

    if not settings.USER_SERVICE_PLANS_ENABLED or not settings.LLM_DISPATCH_SEAM_ENABLED:
        return
    try:
        from app.services.notifications.quotas import managed_quota_alert

        async with async_session_maker() as session, session.begin():
            await session.execute(text("SET LOCAL lock_timeout = '500ms'"))
            await session.execute(text("SET LOCAL statement_timeout = '2000ms'"))
            cycle = await session.scalar(
                select(Cycle)
                .where(Cycle.id == cycle_id, Cycle.allowance_pool == TOKEN_ALLOWANCE_POOL)
                .with_for_update()
            )
            now = datetime.now(timezone.utc)
            if not cycle or not cycle.cycle_started_at <= now < cycle.cycle_ends_at:
                return
            _, policy = await _holder_policy(session, cycle.plan_holder_user_id, now=now, lock_holder=False)
            allowance = policy.token_policy
            if allowance is None or allowance.unit != "token" or not allowance.token_limit:
                return
            await managed_quota_alert(
                session,
                holder_id=cycle.plan_holder_user_id,
                used=cycle.consumed_tokens,
                limit=allowance.token_limit,
                reset_at=cycle.cycle_ends_at,
            )
    except ServicePlanPolicyError:
        return
    except Exception:
        logging.getLogger(__name__).warning("managed_quota_notification_unavailable")
