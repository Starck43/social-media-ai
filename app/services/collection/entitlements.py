"""Connector-owned product capability declarations and requirement derivation.

These are subscription rights declared in `app.integrations.catalog.task_capabilities`,
not provider API scopes or credential grants.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from app.integrations.catalog.task_capabilities import (
    PRODUCT_CAPABILITIES,
    declared_product_capability,
)

CAPABILITIES = PRODUCT_CAPABILITIES


def _value(value: Any) -> str:
    return str(getattr(value, "db_value", getattr(value, "value", value)) or "").lower()


def source_capabilities(sources: Iterable[Any]) -> set[str]:
    required = set()
    for source in sources:
        platform_row = getattr(source, "platform", None)
        platform = _value(getattr(platform_row, "platform_type", platform_row))
        operation = "search" if platform == "vk" and _value(source.source_type) == "search" else "read"
        declared = declared_product_capability(platform, operation)
        # Unknown adapters without a catalog capability fail closed with an unregistered key.
        unknown_platform = platform or "unknown"
        required.add(declared if declared is not None else f"connector.{unknown_platform}.{operation}")
    return required


def intent_capabilities(payload: Mapping[str, Any], *, fallback_platform: str = "vk") -> set[str]:
    plan = payload.get("task_plan")
    plan = plan if isinstance(plan, dict) else {}
    from app.services.collection.intent import parse_collection_intent

    collection = parse_collection_intent({"collection": payload.get("collection") or plan.get("collection") or {}})
    required = set()
    platforms = set(plan.get("platforms") or [fallback_platform])
    discovery = collection.discovery
    if "vk" in platforms and (
        collection.queries or (discovery.queries and (discovery.people or discovery.communities))
    ):
        search_cap = declared_product_capability("vk", "search")
        if search_cap:
            required.add(search_cap)
    # A discovery can create walls; deny missing read rights before doing searches.
    if discovery.queries and (discovery.people or discovery.communities):
        if "vk" in platforms:
            read_cap = declared_product_capability("vk", "read")
            if read_cap:
                required.add(read_cap)
    return required
