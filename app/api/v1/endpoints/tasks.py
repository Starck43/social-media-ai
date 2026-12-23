"""Legacy task reads, previews and migration guidance."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import require_model_perm
from app.schemas.task import (
    TaskPlanPreviewRequest,
    TaskPlanPreviewResponse,
    TaskResponse,
)
from app.types import ActionType


def _write_conflict(schedule_id: int, *commands: str, transferred: bool = True) -> HTTPException:
    # A schedule ID is never a card ID. Only the authorized resolver can
    # supply task_id. Clients must review the current version and intent.
    return HTTPException(
        status_code=409,
        detail={
            "code": "execution_transferred" if transferred else "legacy_write_retired",
            "resolve": f"/api/v2/tasks/legacy/agent/{schedule_id}",
            "after_resolution": list(commands),
        },
    )


router = APIRouter(tags=["tasks"])


# Legacy commands never redirect or translate a schedule ID into a card ID.
@router.post("", include_in_schema=False)
async def retired_create(_user=Depends(require_model_perm("agenttask", ActionType.CREATE))):
    raise HTTPException(409, detail={"code": "legacy_write_retired", "commands": ["POST /api/v2/tasks"]})


@router.post("/run", include_in_schema=False)
@router.post("/run/plan", include_in_schema=False)
async def retired_oneoff(
    _creator=Depends(require_model_perm("agenttask", ActionType.CREATE)),
    _operator=Depends(require_model_perm("agenttask", ActionType.UPDATE)),
):
    raise HTTPException(
        409,
        detail={
            "code": "legacy_write_retired",
            "commands": [
                "POST /api/v2/tasks",
                "POST /api/v2/tasks/{task_id}/plan/preview",
                "POST /api/v2/tasks/{task_id}/plan/publish",
            ],
        },
    )


async def _refuse_schedule_write(task_id: int, *commands: str):
    from sqlalchemy import and_, select

    from app.core.access_catalog import workspace_grants
    from app.core.database import new_session
    from app.core.tenant_context import current_tenant_id
    from app.models.planner import LegacyTaskId, Task
    from app.services.notifications.attention import legacy_schedules_available
    from app.services.planner.canonical_tasks import task_service
    from app.services.planner.legacy_migration import AGENT_NAMESPACE

    tenant = current_tenant_id()
    missing = HTTPException(404, detail="Task not found")
    if not tenant or not 0 < task_id <= 2_147_483_647:
        raise missing
    scope = and_(
        LegacyTaskId.tenant_id == tenant,
        LegacyTaskId.legacy_namespace == AGENT_NAMESPACE,
        LegacyTaskId.legacy_id == task_id,
    )
    owner = LegacyTaskId.details["execution_owner"].as_string()
    async with new_session() as db:
        if await legacy_schedules_available(db):
            # The original row still blocks writes before mapping and after a transferred card is deleted.
            from app.models import AgentTask

            query = (
                select(owner)
                .select_from(AgentTask)
                .outerjoin(LegacyTaskId, scope)
                .where(AgentTask.id == task_id, AgentTask.tenant_id == tenant)
            )
        else:
            # After parking, only a currently visible mapping can supply resolver guidance.
            try:
                _, actor, role = await task_service.action_actor(db, ActionType.VIEW, member_channel="web")
            except PermissionError:
                raise missing from None
            if ("agenttask", ActionType.VIEW) not in workspace_grants(role):
                raise missing
            query = (
                select(owner)
                .select_from(LegacyTaskId)
                .join(Task, (Task.tenant_id == tenant) & (Task.id == LegacyTaskId.task_id))
                .where(scope, LegacyTaskId.readable_mapping(), task_service.visibility(actor, role))
            )
        row = (await db.execute(query)).one_or_none()
    if row is None:
        raise missing
    raise _write_conflict(task_id, *commands, transferred=row[0] == "task_trigger")


@router.patch("/{task_id}", include_in_schema=False)
async def retired_edit(task_id: int, _user=Depends(require_model_perm("agenttask", ActionType.UPDATE))):
    await _refuse_schedule_write(task_id, "PATCH /api/v2/tasks/{task_id}")


@router.patch("/{task_id}/pause", include_in_schema=False)
async def retired_pause(task_id: int, _user=Depends(require_model_perm("agenttask", ActionType.UPDATE))):
    await _refuse_schedule_write(task_id, "POST /api/v2/tasks/{task_id}/schedule")


@router.delete("/{task_id}", include_in_schema=False)
async def retired_delete(task_id: int, _user=Depends(require_model_perm("agenttask", ActionType.DELETE))):
    await _refuse_schedule_write(
        task_id, "POST /api/v2/tasks/{task_id}/delete/preview", "POST /api/v2/tasks/{task_id}/delete"
    )


@router.post("/{task_id}/run", include_in_schema=False)
async def retired_run(task_id: int, _user=Depends(require_model_perm("agenttask", ActionType.UPDATE))):
    await _refuse_schedule_write(task_id, "POST /api/v2/tasks/{task_id}/runs")


@router.get("/vk-connections", response_model=dict)
async def get_vk_connections(
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """List caller-owned VK connections and safe capability metadata."""
    from app.core.tenant_context import current_tenant_id
    from app.services.social.vk_connections import connection_catalog

    tenant_id = current_tenant_id()
    if type(tenant_id) is not int or type(getattr(_user, "id", None)) is not int:
        raise HTTPException(status_code=403, detail="An active workspace member is required")
    try:
        return await connection_catalog(tenant_id=tenant_id, actor_id=_user.id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="vk_access_unavailable") from None


@router.get("/vk-search-categories", response_model=dict)
async def get_vk_search_categories(
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """List declared VK search-result categories and their evidence status.

    Read-only registry metadata shared with every other surface. A `mocked`
    category is implemented and contract-tested but stays unavailable until
    recorded method/profile evidence enables it; deferred and unsupported
    categories carry their bounded reason.
    """
    from app.services.collection.search_categories import category_catalog

    return {"categories": category_catalog(), "gate": "docs/audit/q/q-5.md"}


@router.get("/entitlements", response_model=dict)
async def get_task_entitlements(
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """Inspect current workspace product grants without consuming usage."""
    from app.models.managers.entitlement_manager import EntitlementManager

    return await EntitlementManager().inspect()


async def _preview_entitlements(plan):
    from app.services.collection.entitlement_policy import preview_entitlements

    return await preview_entitlements({"task_plan": plan, "collection": plan.get("collection", {})})


@router.post("/plan", response_model=TaskPlanPreviewResponse)
async def preview_task_plan(
    request: TaskPlanPreviewRequest,
    _user=Depends(require_model_perm("agenttask", ActionType.CREATE)),
):
    """Normalize a social-task request without writing rows or calling a platform."""
    from app.services.task_plans import TaskPlanError, apply_parsed_task_plan, parse_task_plan

    try:
        plan = parse_task_plan(request.task_plan)
        normalized = apply_parsed_task_plan({}, plan, job_type=request.job_type)["task_plan"]
    except (TaskPlanError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    if request.job_type not in {"collect", "analyze"}:
        raise HTTPException(status_code=400, detail="Unsupported job type for a social task plan")
    from app.services.social.vk_task_access import preview_vk_access

    return TaskPlanPreviewResponse(
        task_plan=normalized,
        collection=normalized.get("collection", {}),
        warnings=["VK search availability depends on the configured application profile."],
        entitlements=await _preview_entitlements(normalized),
        vk_access=await preview_vk_access(normalized),
    )


def _task_response(t) -> TaskResponse:
    return TaskResponse(
        id=t.id,
        name=t.name,
        cron_expr=t.cron_expr,
        job_type=t.job_type,
        payload=t.payload or {},
        is_active=t.is_active,
        next_run_at=t.next_run_at,
        last_run_at=t.last_run_at,
        last_status=t.last_status,
        last_error=t.last_error,
        agent_scenario_id=t.agent_scenario_id,
        created_at=t.created_at,
        updated_at=t.updated_at,
    )


@router.get("", response_model=list[TaskResponse])
async def list_tasks(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """List all tasks in the current workspace."""
    from app.services.task_results import schedule_history

    tasks = await schedule_history(limit=limit, offset=offset)
    return [_task_response(t) for t in tasks]


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: int,
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """Get a specific task by ID."""
    from app.services.task_results import schedule_detail

    task = await schedule_detail(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return _task_response(task)


@router.get("/{task_id}/result", response_model=None)
async def get_task_result(
    task_id: int,
    job_id: Optional[int] = None,
    limit: int = Query(default=5, ge=1, le=10),
    _user=Depends(require_model_perm("agenttask", ActionType.VIEW)),
):
    """Return bounded task progress and permission-filtered result summaries."""
    from app.services.task_results import task_result

    return await task_result(task_id, job_id=job_id, limit=limit)


@router.post("/{task_id}/runs/{job_id}/digest/send", response_model=dict)
async def send_composed_task_digest(
    task_id: int,
    job_id: int,
    confirmed: bool = Query(False, description="Explicit confirmation to send this frozen run report"),
    _user=Depends(require_model_perm("digestrun", ActionType.CREATE)),
):
    """Deliver a retained generated report; preview and generation never call this."""
    if confirmed is not True:
        raise HTTPException(status_code=400, detail="Explicit report delivery confirmation required")
    from app.services.task_digest_delivery import send_task_digest

    try:
        return await send_task_digest(task_id, job_id)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Report delivery is not permitted") from None
    except Exception:
        raise HTTPException(status_code=409, detail="Inspect retained delivery receipts before retrying") from None
