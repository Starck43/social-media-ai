"""Canonical TaskRun handler for `planner.read_calendar` (P22-T93)."""

from __future__ import annotations

from app.services.task_parameters import parse_step_parameters
from app.services.task_run_operations import StepOutput

from .adapters import FirstPartyPlannerCalendarAdapter
from .contracts import WorkDiscoveryFilter

_SCOPE_MAP = {
    "mine": "planner:mine",
    "team": "planner:team",
    "calendar": "calendar:workspace",
}


async def read_planner_calendar(session, context, step, inputs, resources):
    """Execute read-only first-party planner/calendar discovery and emit provenance references."""
    params = parse_step_parameters("planner.read_calendar", step.parameters)
    scope = _SCOPE_MAP.get(params.scope, "planner:mine")
    adapter = FirstPartyPlannerCalendarAdapter()
    page = await adapter.discover(
        session,
        scope=scope,  # type: ignore[arg-type]
        filters=WorkDiscoveryFilter(
            query=params.query,
            status=params.status,
            limit=int(params.max_items),
        ),
    )
    items_payload = [
        {
            "provider_id": item.provider_id,
            "source_kind": item.source_kind,
            "external_id": item.external_id,
            "source_key": item.source_key,
            "title": item.title,
            "status": item.status,
            "due_at": item.due_at,
            "read_only": True,
        }
        for item in page.items
    ]
    reference = {
        "kind": "work_calendar_snapshot",
        "provider": "planner",
        "scope": scope,
        "count": len(items_payload),
        "truncated": page.truncated,
        "read_only": True,
        "source_keys": [item["source_key"] for item in items_payload],
    }
    coverage = {
        "provider": "planner",
        "scope": scope,
        "availability": page.availability.value,
        "count": len(items_payload),
        "read_only": True,
    }
    return StepOutput(items_payload, len(items_payload), references=(reference,), coverage=(coverage,))
