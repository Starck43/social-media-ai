"""Canonical TaskRun handler for `planner.read_calendar` (P22-T93)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services.task_parameters import parse_step_parameters
from app.services.task_run_operations import StepOutput, date_window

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
    scope = _SCOPE_MAP[params.scope]
    window = None
    if params.scope == "calendar":
        effective = context.effective_at.astimezone(timezone.utc)
        if params.window:
            first, last = date_window(params.window, effective)
        else:
            first = effective.date()
            last = first + timedelta(days=29)
        window = (
            datetime.combine(first, datetime.min.time(), timezone.utc),
            datetime.combine(last + timedelta(days=1), datetime.min.time(), timezone.utc),
        )
    adapter = FirstPartyPlannerCalendarAdapter()
    page = await adapter.discover(
        session,
        scope=scope,  # type: ignore[arg-type]
        principal=(context.tenant_id, context.principal_id),
        window=window,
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
    return StepOutput(
        items_payload, len(items_payload), references=(reference,), coverage=(coverage,), truncated=page.truncated
    )
