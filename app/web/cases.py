"""Procurement cases, authorized evidence handoff, and explicit capability states (P12-T05 / P22-T94).

Provides the `/cases` (`/web/cases`) route with:
- authorized case evidence catalog (`KnowledgeSnippet.objects.visible`)
- active navigation section (`section="cases"`) and Chat dock defaults
- server-authorized handoff to Chat (`context_type=case`) and canonical Tasks (`origin=case`)
  with optional scenario customization
- authoritative links to visible canonical Tasks, TaskRun results, and linked Documents
- explicit ready vs unavailable states (no unbuilt placeholder treated as delivered).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from app.services.knowledge.workspace import snippet_rows
from app.web.deps import render

router = APIRouter()


def _perms_can(perms: Any, model_name: str, catalog_key: str, action: str) -> bool:
    if perms is None:
        return False
    return bool(perms.can(model_name, action) or perms.can(catalog_key, action))


@router.get("/cases")
async def cases_page(request: Request, boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$")):
    """Render procurement cases with authorized evidence, task/context handoff, and result links."""
    from app.services.cases.handoff import (
        CASES_CAPABILITY_STATES,
        linked_outputs_for_cases,
        scenario_choices_for_cases,
    )

    perms = getattr(getattr(request, "state", None), "web_perms", None)
    if perms is not None and not _perms_can(perms, "botaction", "scheduling.action", "view"):
        from app.web.deps import render_section_denied
        from app.web.nav import NAV_ITEMS

        cases_item = next(item for item in NAV_ITEMS if item.key == "cases")
        return render_section_denied(request, cases_item)

    evidence_rows = await snippet_rows("case", boundary)
    can_view_sources = _perms_can(perms, "source", "collection.source", "view") if perms is not None else True
    can_create_task = _perms_can(perms, "plannertask", "planner.task", "create")
    can_view_tasks = _perms_can(perms, "plannertask", "planner.task", "view")
    can_view_scenarios = _perms_can(perms, "agentscenario", "analysis.scenario", "view")
    can_create_scenario = _perms_can(perms, "agentscenario", "analysis.scenario", "create")
    can_open_chat = bool(perms is not None and getattr(perms, "can_open_chat", False))

    linked: dict[str, Any] = {
        "tasks_by_case": {},
        "documents_by_case": {},
        "tasks_access_state": "available" if can_view_tasks else "denied",
        "documents_access_state": "available" if can_view_sources else "denied",
    }
    scenario_choices: list[dict[str, Any]] = []

    if perms is not None:
        case_ids = [row["id"] for row in evidence_rows if isinstance(row, dict) and isinstance(row.get("id"), int)]
        if case_ids:
            linked = await linked_outputs_for_cases(case_ids, boundary=boundary, perms=perms)
        if can_create_task and can_view_scenarios:
            scenario_choices = await scenario_choices_for_cases(perms=perms)

    service_ctx: dict[str, Any] = {}
    if not evidence_rows:
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "cases")

    return render(
        request,
        "web/cases.html",
        section="cases",
        **service_ctx,
        evidence_rows=evidence_rows,
        boundary=boundary,
        can_view_sources=can_view_sources,
        can_create_task=can_create_task,
        can_view_tasks=can_view_tasks,
        can_view_scenarios=can_view_scenarios,
        can_create_scenario=can_create_scenario,
        can_open_chat=can_open_chat,
        linked_tasks_by_case=linked["tasks_by_case"],
        linked_documents_by_case=linked["documents_by_case"],
        tasks_access_state=linked["tasks_access_state"],
        documents_access_state=linked["documents_access_state"],
        scenario_choices=scenario_choices,
        capability_states=CASES_CAPABILITY_STATES,
    )
