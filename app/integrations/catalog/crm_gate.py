"""Connector gate for the `crm` scenario task type (P22-T75)."""

from app.types.enums.analysis_types import ScenarioTaskType

# Providers that make the `crm` task type creatable. Extend here, never with a per-brand branch in the UI.
CRM_PROVIDERS: frozenset[str] = frozenset({"bitrix24"})


def creatable_task_types(connected_provider_ids) -> tuple[str, ...]:
    """Scenario task types offered in creation; `crm` needs at least one usable CRM connection."""
    has_crm = any(str(p or "").strip().lower() in CRM_PROVIDERS for p in connected_provider_ids or ())
    return tuple(v for v in ScenarioTaskType.values() if v != ScenarioTaskType.CRM.value or has_crm)
