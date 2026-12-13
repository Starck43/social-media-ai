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


# Only contact known catalogs. Never probe an arbitrary URL supplied in a form.
# Sources and provider-specific values: docs/audit/p22/chat-model-reasoning.md.
_CATALOGS = {
    "https://openrouter.ai/api/v1": {},
    "https://api.inceptionlabs.ai/v1": {"mercury-3": ("instant", "low", "medium", "high")},
    "https://api.river.ai/v1": {"zai-org/GLM-5.3-Flash": ("low", "high", "max")},
    "https://zro.moonmath.ai/v1": {"deepseek-v4.1-flash": ("none", "low", "high", "max")},
}


async def _public_models(base):
    import asyncio
    import json

    from app.services.ai.provider_egress import provider_destination, provider_http_client

    async with asyncio.timeout(6), provider_http_client() as client:
        async with client.stream(
            "GET", provider_destination(base, "/models"), headers={"Accept-Encoding": "identity"}, timeout=6
        ) as response:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                return []
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > 4 * 1024 * 1024:
                    return []
                body.extend(chunk)
    payload = json.loads(body)
    rows = payload.get("data") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else []


async def discover_efforts(provider, model_ids):
    """One optional anonymous catalog read per create bundle. Never send model IDs or keys."""
    if not model_ids or getattr(provider, "api_format", None) != "openai":
        return {}
    base = provider.base_url.rstrip("/")
    if base not in _CATALOGS:
        return {}
    found = {mid: levels for mid, levels in _CATALOGS[base].items() if mid in model_ids}
    # ZRO and River require authentication for /models. Never decrypt a
    # personal key merely to populate a form.
    if not provider.is_active or base not in {"https://openrouter.ai/api/v1", "https://api.inceptionlabs.ai/v1"}:
        return found
    try:
        rows = await _public_models(base)
    except Exception:
        # Discovery is optional. Do not log provider responses or fail a catalog save.
        return found
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] not in model_ids:
            continue
        reasoning = row.get("reasoning")
        levels = reasoning.get("supported_efforts") if isinstance(reasoning, dict) else None
        if levels is None:
            levels = row.get("supported_reasoning_efforts")
        if isinstance(levels, list):
            found[row["id"]] = tuple(level for level in EFFORT_LABELS if level in levels)
    return found
