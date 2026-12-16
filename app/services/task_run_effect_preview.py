"""Read-only cached keyword evaluation; never reserve or release an effect."""

from collections.abc import Iterable
from types import SimpleNamespace

from app.services.ai.trigger_evaluator import TriggerEvaluator
from app.services.execution_plan_contracts import MAX_EFFECT_PREVIEW_ITEMS, NativeEffectPreview
from app.types import BotTriggerType

MAX_GUARD_VALUE = 2147483647
MAX_EFFECT_PREVIEW_TEXT = 16384


async def preview_keywords(config: NativeEffectPreview, texts: Iterable[str | None]) -> dict:
    """Reuse the existing literal matcher with no legacy task or action identity."""
    items = [{"text": value or ""} for value in texts]
    if len(items) > MAX_EFFECT_PREVIEW_ITEMS or any(len(item["text"]) > MAX_EFFECT_PREVIEW_TEXT for item in items):
        raise ValueError("invalid_effect_preview")
    trigger = SimpleNamespace(
        trigger_type=BotTriggerType.KEYWORD_MATCH,
        trigger_config={
            "keywords": config.keywords,
            "mode": config.mode,
            "case_sensitive": config.case_sensitive,
        },
    )
    matching = await TriggerEvaluator().should_analyze(items, trigger)
    return {
        "scanned": len(items),
        "matched": len(matching),
        "rate_limit_per_hour": config.rate_limit_per_hour,
        "cooldown_seconds": config.cooldown_seconds,
        "guard_state": "not_reserved",
    }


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
