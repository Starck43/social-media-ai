"""Personal browser folder UI and metadata-only scan endpoints."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.browser_folders import FolderConflict, FolderLimit, authorize_folder, folder_status, transition
from app.services.planner.tasks import PlannerUnavailable

from .deps import csrf_token, ensure_csrf, templates

router = APIRouter(prefix="/browser-folders")
_PRIVATE = {"Cache-Control": "private, no-store"}
_MAX_INT = 2_147_483_647


def _actor(request):
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or not tenant_id:
        raise HTTPException(403)
    return tenant_id, user.id


@router.get("")
async def browser_folders(
    request: Request,
    task_id: int | None = Query(None, gt=0, le=_MAX_INT),
    folder_id: UUID | None = None,
):
    tenant_id, user_id = _actor(request)
    try:
        await authorize_folder(tenant_id, user_id, task_id, folder_id)
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(404) from None
    return templates.TemplateResponse(
        request=request,
        name="web/browser_folders.html",
        context={
            "csrf": csrf_token(request),
            "browser_user_id": user_id,
            "browser_tenant_id": tenant_id,
            "browser_task_id": task_id,
            "browser_folder_id": str(folder_id) if folder_id else "",
        },
        headers={
            **_PRIVATE,
            "Content-Security-Policy": (
                "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            ),
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/selection-context")
async def selection_context(request: Request):
    """Revalidate the current Settings principal without inspecting any device folder or scan."""
    from app.core.database import async_session_maker
    from app.integrations.catalog.task_capabilities import connector_product_capabilities
    from app.models.managers.workspace_connection_manager import _authorize
    from app.services.tenancy.entitlements import decide

    tenant_id, user_id = _actor(request)
    tenant = getattr(request.state, "tenant", None)
    if request.query_params or tenant is None or tenant.id != tenant_id:
        raise HTTPException(403, headers=_PRIVATE)
    if not decide(tenant, connector_product_capabilities("local_gateway")).allowed:
        raise HTTPException(403, headers=_PRIVATE)
    try:
        async with async_session_maker() as session, session.begin():
            await _authorize(session, tenant_id, user_id, write=True, require_source_view=True)
    except PermissionError:
        raise HTTPException(403, headers=_PRIVATE) from None
    return JSONResponse({"tenant_id": tenant_id, "user_id": user_id}, headers=_PRIVATE)


@router.get("/status")
async def status(request: Request):
    tenant_id, user_id = _actor(request)
    try:
        items = await folder_status(tenant_id, user_id)
    except PermissionError:
        raise HTTPException(403) from None
    return JSONResponse({"items": items, "user_id": user_id, "tenant_id": tenant_id}, headers=_PRIVATE)


class _Progress(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(gt=0, le=_MAX_INT)
    tenant_id: int = Field(gt=0, le=_MAX_INT)
    folder_id: UUID
    task_id: int | None = Field(None, gt=0, le=_MAX_INT)
    lease: str = Field("", max_length=64)
    processed: int | None = Field(None, ge=0, le=_MAX_INT)


@router.post("/{operation}")
async def change(request: Request, operation: Literal["start", "heartbeat", "pause", "complete", "remove"]):
    tenant_id, user_id = _actor(request)
    async with request.form(max_files=0, max_fields=7) as form:
        fields = dict(form)
        if len(fields) != len(form.multi_items()):
            raise HTTPException(400)
        if not ensure_csrf(request, fields.pop("_csrf", "")):
            raise HTTPException(403)
        if fields.get("task_id") == "":
            fields.pop("task_id")
        try:
            progress = _Progress.model_validate(fields)
        except ValidationError:
            raise HTTPException(400) from None
    if (progress.tenant_id, progress.user_id) != (tenant_id, user_id):
        raise HTTPException(403)
    if operation not in ("start", "remove") and progress.processed is None:
        raise HTTPException(400)
    try:
        result = await transition(operation, **progress.model_dump())
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(404) from None
    except FolderLimit:
        raise HTTPException(429) from None
    except FolderConflict:
        raise HTTPException(409) from None
    return JSONResponse(result, headers=_PRIVATE)
