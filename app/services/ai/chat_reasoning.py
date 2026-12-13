"""Explicit provider capabilities. Never infer effort levels from a model name."""

EFFORT_LABELS = {
    "none": "Без размышлений",
    "instant": "Мгновенно",
    "minimal": "Минимально",
    "low": "Низкая",
    "medium": "Средняя",
    "high": "Высокая",
    "xhigh": "Очень высокая",
    "max": "Максимальная",
}


def supported_efforts(model):
    adapter = getattr(model, "provider_format", None) or getattr(getattr(model, "provider", None), "api_format", None)
    if adapter != "openai":
        return ()
    configured = (getattr(model, "reasoning_efforts", None) or "").split(",")
    return tuple(value for value in EFFORT_LABELS if value in configured)
