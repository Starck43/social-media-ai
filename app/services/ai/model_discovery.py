"""Bounded model metadata discovery at creation. Never dispatch generation."""

from decimal import Decimal, InvalidOperation

from app.services.ai.chat_reasoning import EFFORT_LABELS

# Only contact known catalogs. Never probe an arbitrary URL supplied in a form.
# Sources and provider-specific values: docs/audit/p22/chat-model-reasoning.md.
_CATALOGS = {
    "https://openrouter.ai/api/v1": {},
    "https://api.inceptionlabs.ai/v1": {"mercury-3": ("instant", "low", "medium", "high")},
    "https://api.river.ai/v1": {"zai-org/GLM-5.3-Flash": ("low", "high", "max")},
    "https://zro.moonmath.ai/v1": {"deepseek-v4.1-flash": ("none", "low", "high", "max")},
}


_AUTHENTICATED = {"https://api.river.ai/v1", "https://zro.moonmath.ai/v1"}


async def _catalog_rows(provider, base):
    import asyncio
    import json

    from app.services.ai.provider_egress import credential_headers, provider_destination, provider_http_client

    headers = {"Accept-Encoding": "identity"}
    if base in _AUTHENTICATED:
        if not provider.owner_user_id:
            return []
        headers.update(credential_headers(provider.auth_header, provider.get_api_key()))
    async with asyncio.timeout(6), provider_http_client() as client:
        async with client.stream("GET", provider_destination(base, "/models"), headers=headers, timeout=6) as response:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                return []
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > 4 * 1024 * 1024:
                    return []
                body.extend(chunk)
    payload = json.loads(body, parse_float=Decimal)
    rows = payload.get("data") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else []


def _rate(value, unit):
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool) or len(str(value)) > 40:
        return None
    try:
        price = Decimal(value)
        if not price.is_finite() or price < 0 or (price and not -14 <= price.adjusted() <= 9):
            return None
        raw = price * unit
        if raw < 10**10 and raw == raw.quantize(Decimal("0.00000001")):
            return raw
    except InvalidOperation:
        pass
    return None


def _object(value):
    return value if isinstance(value, dict) else {}


def _known(values, allowed):
    return [v for v in allowed if v in values] if isinstance(values, list) else []


def _metadata(row, base):
    fields = {}
    levels = _object(row.get("reasoning")).get("supported_efforts", row.get("supported_reasoning_efforts"))
    if isinstance(levels, list):
        fields["reasoning_efforts"] = _known(levels, EFFORT_LABELS)
    # An input-only ceiling is a conservative budget when the total window is absent.
    limits = {
        "context_window_tokens": row.get("context_length", row.get("context_window", row.get("max_input_tokens"))),
        "max_output_tokens": row.get(
            "max_output_length",
            row.get("max_output_tokens", _object(row.get("top_provider")).get("max_completion_tokens")),
        ),
    }
    fields.update({key: v for key, v in limits.items() if type(v) is int and 0 < v < 2**31})
    arch = _object(row.get("architecture"))
    inputs = _known(row.get("input_modalities", arch.get("input_modalities")), ("text", "image", "audio", "file"))
    if inputs:
        fields["input_capabilities"] = inputs
    endpoints = {
        "chat.completions": "chat",
        "completions": "completion",
        "embeddings": "embedding",
        "images.generations": "image_generation",
        "audio.transcriptions": "transcript",
    }
    ops = [endpoints[k] for k in _known(row.get("supported_endpoints"), endpoints)]
    if row.get("mode") == "chat" and "chat" not in ops:
        ops.append("chat")
    if ops:
        fields["operation_capabilities"] = ops
    outputs = _known(
        row.get("output_modalities", arch.get("output_modalities")), ("text", "image", "audio", "video", "embedding")
    )
    if outputs and len(",".join(outputs)) <= 20:
        fields["model_type"] = ",".join(outputs)
    # Only these two schemas document USD per token. A tier schedule cannot
    # be represented by one pair of flat rates.
    if base in {"https://api.inceptionlabs.ai/v1", "https://openrouter.ai/api/v1"}:
        pricing = _object(row.get("pricing"))
        if pricing.get("overrides") or pricing.get("tiers"):
            fields["rates"] = {}
        elif pricing:
            fields["rates"] = pricing
    return fields


async def discover_models(provider, model_ids):
    if not model_ids or getattr(provider, "api_format", None) != "openai":
        return {}
    base = provider.base_url.rstrip("/")
    if base not in _CATALOGS:
        return {}
    found = {mid: {"reasoning_efforts": list(levels)} for mid, levels in _CATALOGS[base].items() if mid in model_ids}
    if not provider.is_active or (base in _AUTHENTICATED and not getattr(provider, "encrypted_api_key", None)):
        return found
    try:
        rows = await _catalog_rows(provider, base)
    except Exception:
        # Metadata is optional. Do not expose credentials or response bodies.
        return found
    for row in rows:
        mid = _object(row).get("id")
        if isinstance(mid, str) and mid in model_ids:
            found.setdefault(mid, {}).update(_metadata(row, base))
    return found


def apply_metadata(data, metadata):
    """Fill omitted fields only. Return levels separately for SQLAdmin's multi-select."""
    for key, value in metadata.items():
        if key not in {"rates", "reasoning_efforts"} and not data.get(key):
            data[key] = value
    rates = metadata.get("rates", {})
    unit = data.get("pricing_token_unit", 1000000)
    if unit in (1000, 1000000):
        incoming = _rate(rates.get("prompt"), unit)
        outgoing = _rate(rates.get("completion"), unit)
        if incoming is not None and outgoing is not None:
            if "input_cost_per_1k" not in data and "output_cost_per_1k" not in data:
                data.update(
                    input_price=incoming,
                    output_price=outgoing,
                    pricing_state="priced" if incoming or outgoing else "free",
                )
            data.setdefault("input_cost_per_1k", incoming)
            data.setdefault("output_cost_per_1k", outgoing)
            if data.get("cache_read_cost_per_1m") is None:
                cache = _rate(rates.get("input_cache_read", rates.get("input_cache_reads")), 1000000)
                if cache is not None:
                    data["cache_read_cost_per_1m"] = cache
    if "rates" in metadata and "input_cost_per_1k" not in data and "output_cost_per_1k" not in data:
        data["pricing_state"] = "undefined"
    return metadata.get("reasoning_efforts", [])


def sync_rates(data, model):
    """Keep exact rates in the same unit as legacy fields on subsequent edits."""
    if not any(k in data for k in ("input_cost_per_1k", "output_cost_per_1k")):
        return
    if getattr(model, "pricing_state", None) not in ("priced", "free"):
        return
    for side in ("input", "output"):
        key = f"{side}_cost_per_1k"
        data[f"{side}_price"] = data.get(key, getattr(model, f"{side}_price", None))
    data["pricing_state"] = "priced" if data["input_price"] or data["output_price"] else "free"
