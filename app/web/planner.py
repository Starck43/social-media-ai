"""Retired planner page: compatibility links into the unified task hub.

`/web/tasks` owns the task surface. The routes here only keep old bookmarks,
notification links and the P22-T06 legacy mapping working; `invoke` stays the
shared translation of planner-service refusals for the web routers that reuse it.
"""

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import RedirectResponse

from app.services.planner.tasks import PlannerConflict, PlannerUnavailable

router = APIRouter()


async def invoke(operation):
    try:
        return await operation
    except PlannerUnavailable:
        raise HTTPException(404, "Task unavailable") from None
    except PlannerConflict:
        raise HTTPException(409, "Task changed; refresh before editing") from None
    except PermissionError:
        raise HTTPException(403, "Planner access denied") from None
    except ValueError:
        raise HTTPException(422, "Invalid planner fields") from None


@router.get("/planner")
async def planner_page(request: Request):
    """The list and board live in the hub; keep section gating and redirect."""
    return RedirectResponse("/web/tasks", status_code=302)


@router.get("/planner/{task_id}/edit")
async def planner_task_page(request: Request, task_id: int = Path(gt=0)):
    """Keep old task links on their canonical card through the verified mapping."""
    from app.services.planner.legacy_migration import PLANNER_NAMESPACE
    from app.web.task_surface import legacy_task_link

    canonical = await legacy_task_link(request, PLANNER_NAMESPACE, task_id, edit=True)
    if canonical is not None:
        return canonical
    return RedirectResponse("/web/tasks", status_code=302)
