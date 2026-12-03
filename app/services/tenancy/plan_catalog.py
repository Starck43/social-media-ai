"""Versioned static plan -> capability and daily quota catalog."""

from dataclasses import dataclass, field

CATALOG_VERSION = 1


@dataclass(frozen=True)
class PlanGrant:
    capabilities: tuple[str, ...]
    daily_quotas: dict[str, int] = field(default_factory=dict)


PLAN_CATALOG = {
    "starter": PlanGrant(("connector.vk.read", "connector.telegram.read")),
    "pro": PlanGrant(("connector.vk.read", "connector.vk.search", "connector.telegram.read")),
    "business": PlanGrant(("*",)),
}


def grants_capability(pattern: str, capability: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        prefix = pattern[:-1]
        return capability.startswith(prefix) and len(capability) > len(prefix)
    return pattern == capability
