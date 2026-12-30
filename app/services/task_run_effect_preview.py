"""Read-only cached keyword evaluation; never reserve or release an effect."""

from collections.abc import Iterable
from contextlib import contextmanager

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.models import Platform, Source
from app.services.ai.trigger_evaluator import TriggerEvaluator
from app.services.execution_plan_contracts import MAX_EFFECT_PREVIEW_ITEMS, ExecutionPlanError, NativeEffectPreview
from app.services.social.vk_connections import without_vk_renewal
from app.types import PlatformType

MAX_GUARD_VALUE = 2147483647
MAX_EFFECT_PREVIEW_TEXT = 16384


@contextmanager
def effect_preview_resources(plan):
    """Fence all resource resolution for preview; ordinary plans are untouched."""
    if plan.effect_rehearsal is not None:
        from app.services.task_run_effect_claim import require_synthetic_effect

        require_synthetic_effect()
    elif plan.effect_preview is None:
        yield
        return
    elif not settings.NATIVE_EFFECT_PREVIEW_ENABLED:
        raise ExecutionPlanError("unsupported_execution_effects")
    with without_vk_renewal():
        yield


async def lock_effect_preview_source(session, tenant_id: int, source_id: int) -> None:
    """Pin lifecycle rows before canonical resource checks; never wait on a source writer."""
    query = (
        select(Source.id)
        .join(Platform)
        .where(
            Source.id == source_id,
            Source.available_for_task_binding(tenant_id),
            Platform.platform_type == PlatformType.VK,
            Platform.is_active.is_(True),
        )
        .with_for_update(read=True, of=(Source, Platform), nowait=True)
    )
    try:
        selected = await session.scalar(query)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03":
            raise ExecutionPlanError("resource_unavailable") from None
        raise
    if selected is None:
        raise ExecutionPlanError("resource_unavailable")


async def preview_keywords(config: NativeEffectPreview, texts: Iterable[str | None]) -> dict:
    """Reuse the existing literal matcher with no legacy task or action identity."""
    items = [{"text": value or ""} for value in texts]
    if len(items) > MAX_EFFECT_PREVIEW_ITEMS or any(len(item["text"]) > MAX_EFFECT_PREVIEW_TEXT for item in items):
        raise ValueError("invalid_effect_preview")
    # Use the exact legacy literal matcher without the dispatcher for trigger
    # kinds (which logs counts). Private preview counts stay in the receipt only.
    matching = await cached_keyword_matches(config, items)
    return {
        "scanned": len(items),
        "matched": len(matching),
        "rate_limit_per_hour": config.rate_limit_per_hour,
        "cooldown_seconds": config.cooldown_seconds,
        "guard_state": "not_reserved",
    }


async def cached_keyword_matches(config: NativeEffectPreview, items: list[dict]) -> list[dict]:
    return await TriggerEvaluator()._filter_by_keywords(
        items, {"keywords": config.keywords, "mode": config.mode, "case_sensitive": config.case_sensitive}
    )


def safe_effect_preview(raw) -> dict | None:
    """Expose only bounded counts and configured limits, never an effect authorization."""
    if not isinstance(raw, dict) or raw.get("guard_state") != "not_reserved":
        return None
    scanned, matched = raw.get("scanned"), raw.get("matched")
    if type(scanned) is not int or type(matched) is not int or not 0 <= matched <= scanned <= MAX_EFFECT_PREVIEW_ITEMS:
        return None
    result = {"scanned": scanned, "matched": matched, "guard_state": "not_reserved"}
    for name in ("rate_limit_per_hour", "cooldown_seconds"):
        value = raw.get(name)
        if value is not None and (type(value) is not int or not 0 <= value <= MAX_GUARD_VALUE):
            return None
        result[name] = value
    return result


def disk_create_confirmation(intent, *, supplied=None):
    """Sign only the exact opaque intent. Never serialize a path, credential or body."""
    from itsdangerous import BadData, URLSafeTimedSerializer

    signer = URLSafeTimedSerializer(settings.SECRET_KEY, salt="yandex-create-v1")
    if supplied is None:
        return signer.dumps(intent)
    try:
        if isinstance(supplied, str) and len(supplied) <= 512 and signer.loads(supplied, max_age=300) == intent:
            return
    except BadData:
        pass
    raise PermissionError("disk_create_preview_required")
