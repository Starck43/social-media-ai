"""Task editor catalogs and redirects for retired agent-task pages."""

from fastapi import Path

from .task_shared import RedirectResponse, Request, Response, action_tenant_id, guard_web, router


@router.get("/vk-connections")
async def web_vk_connections(request: Request):
    """Return safe VK connection options for the authenticated task editor."""
    denied = guard_web(request, "agenttask", "view", back="/tasks")
    if denied is not None:
        return denied
    from app.core.permissions import get_current_user
    from app.services.social.vk_connections import connection_catalog

    actor = get_current_user()
    tenant_id = action_tenant_id(request)
    actor_id = getattr(actor, "id", None)
    if type(tenant_id) is not int or type(actor_id) is not int:
        return Response(status_code=403)
    try:
        return await connection_catalog(tenant_id=tenant_id, actor_id=actor_id)
    except PermissionError:
        return Response(status_code=403, content="vk_access_unavailable")


@router.get("/vk-search-categories")
async def web_vk_search_categories(request: Request):
    """Return the declared VK search-result categories for the task editor.

    The same shared catalog the API, CLI, admin and agent surfaces read; the
    editor renders it read-only with each category's honest status.
    """
    denied = guard_web(request, "agenttask", "view", back="/tasks")
    if denied is not None:
        return denied
    from app.services.collection.search_categories import category_catalog

    return {"categories": category_catalog(), "gate": "docs/audit/q/q-5.md"}


@router.get("/")
async def legacy_tasks_list(request: Request):
    raw_id = request.query_params.get("task_id", "")
    if len(raw_id) <= 10 and raw_id.isascii() and raw_id.isdecimal() and 0 < int(raw_id) <= 2_147_483_647:
        return await legacy_task_edit(request, int(raw_id))
    return RedirectResponse("/web/tasks", status_code=303)


@router.get("/{task_id}/edit")
async def legacy_task_edit(request: Request, task_id: int = Path(gt=0, le=2_147_483_647)):
    from app.services.planner.legacy_migration import AGENT_NAMESPACE

    from .task_surface import legacy_task_link

    target = await legacy_task_link(request, AGENT_NAMESPACE, task_id, edit=True)
    return target if target is not None else RedirectResponse("/web/tasks", status_code=303)


@router.get("/legacy/agent/{task_id}")
async def legacy_agent_card(request: Request, task_id: int = Path(gt=0, le=2_147_483_647)):
    """Resolve an AgentTask link at click time using the current actor's visibility."""
    from app.services.planner.legacy_migration import AGENT_NAMESPACE

    from .task_surface import legacy_task_link

    target = await legacy_task_link(request, AGENT_NAMESPACE, task_id)
    if target is None:
        target = RedirectResponse("/web/tasks", status_code=303)
    target.headers["Cache-Control"] = "private, no-store"
    return target
