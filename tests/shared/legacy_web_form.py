"""Pre-T100 Web source mutations and form admission for historical comparisons."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse, Response

from app.models import AgentScenario, AgentTask, Source
from app.web.deps import add_flash
from tests.shared.legacy_task_forms import _check_task_sources


async def _replace_task_sources(
    task_id: int,
    source_ids: list[int],
    tenant_id: int,
    *,
    session: Any = None,
) -> None:
    """Replace the task's m2m source links with the given set.

    Pass `session` from a caller that also writes the task row: the links then
    commit or roll back with it, so a refused link write cannot leave a
    half-saved task behind.
    """
    from app.models.managers.agent_task_manager import AgentTaskManager

    await _check_task_sources(source_ids, tenant_id, task_id=task_id)
    await AgentTaskManager().set_sources(task_id, source_ids, session=session)


async def _activate_selected_sources(tenant_id: int, source_ids: list[int]) -> None:
    """Flip a checked-but-deactivated source active.

    The operator ticked the source for a reason — it is the source this task
    should collect from — so a checked row that stays off would either keep the
    task unactivatable or make it run over "all active" and ignore exactly the
    source that was picked. Checked sources become active, inside the workspace
    scope. Runs *before* `_can_activate`, so a task whose only flaw was a
    deactivated source becomes activatable in the same save.
    """
    from app.core.tenant_context import tenant_scope
    from app.models import Source

    if not source_ids:
        return
    with tenant_scope(tenant_id):
        for source in await Source.objects.filter(id__in=source_ids):
            if not source.is_active:
                await Source.objects.update_by_id(source.id, is_active=True)


async def _can_activate(
    tenant_id: int,
    job_type: str,
    source_ids: list[int],
    scenario_id: int | None,
    *,
    payload: dict[str, Any] | None = None,
) -> str | None:
    """Return why the task cannot be activated, or None if it can.

    A task is only activatable when its scenario (if one is chosen) is active
    and, for a source-based job type (collect/analyze), it has at least one
    active source to operate on: an explicit active linked source, or (with no
    linked sources, which works over "all active sources") any active source in
    the workspace. Workspace/memory-level types need no source.
    """
    from app.core.tenant_context import tenant_scope
    from app.models.managers.agent_task_manager import AgentTaskManager

    with tenant_scope(tenant_id):
        if scenario_id is not None:
            scenario = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            if scenario is None or not scenario.is_active:
                return "выбранный сценарий деактивирован"

        if not AgentTaskManager.requires_sources(job_type):
            return None
        plan = payload.get("task_plan") if isinstance(payload, dict) else None
        collection = plan.get("collection") if isinstance(plan, dict) else None
        discovery = collection.get("discovery") if isinstance(collection, dict) else None
        if (
            isinstance(plan, dict)
            and plan.get("source_scope") == "discovery"
            and isinstance(collection, dict)
            and (
                collection.get("queries")
                or (
                    isinstance(discovery, dict)
                    and discovery.get("queries")
                    and (discovery.get("people") or discovery.get("communities"))
                )
            )
        ):
            return None
        if source_ids:
            sources = await Source.objects.filter(id__in=source_ids)
            inactive = sorted(s.name for s in sources if not s.is_active)
            if inactive and not any(s.is_active for s in sources):
                names = ", ".join(inactive)
                return f"все привязанные источники деактивированы: {names}"
            return None

        active = await Source.objects.filter(is_active=True).values(Source.id).rows()
        if not active:
            return f"для типа «{job_type}» не выбран ни один источник, а в воркспейсе нет активных источников"
        return None


async def _unified_analysis_scenario_block(
    tenant_id: int, scenario_id: int | None, *, allow_inactive_selected: bool = False
) -> str | None:
    """Require methodology for web-created collect-and-analyze tasks."""
    from app.core.tenant_context import tenant_scope

    with tenant_scope(tenant_id):
        if scenario_id is not None:
            scenario = await AgentScenario.objects.get(id=scenario_id, tenant_id=tenant_id)
            if scenario is None:
                return "выбранный сценарий недоступен в этом workspace"
            return None if scenario.is_active or allow_inactive_selected else "выбранный сценарий деактивирован"
        default_scenario = await AgentScenario.objects.get_default_scenario(tenant_id=tenant_id)
        if default_scenario is not None:
            return None
    return "создайте активный сценарий и выберите его для анализа"


async def _duplicate_name(request: Request, back: str, name: str, exclude_id: int | None = None) -> Response | None:
    """Refuse a task name already taken in this workspace.

    `(tenant_id, name)` is unique, so the insert would raise `IntegrityError`
    and surface as a 500 — which is what a second click on "Сохранить и
    выполнить" produced: the first click had already created the row and was
    still running its job, so the retry collided with itself and the operator
    saw a stack trace instead of a message. Checked here so the collision is
    reported as what it is; the unique constraint stays the real guard, since a
    check and an insert cannot be made atomic from here.
    """
    query = AgentTask.objects.filter(name=name, tenant_id=request.state.tenant_id)
    if exclude_id is not None:
        query = query.exclude(id=exclude_id)
    existing = await query.first()
    if existing is None:
        return None
    add_flash(
        request,
        "error",
        f"Задача «{name}» уже существует. Выберите другое название или откройте её для повторного запуска.",
    )
    return RedirectResponse(back, status_code=302)
