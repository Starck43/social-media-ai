"""Default-off read UI for the saved cloud catalog; never a provider proxy."""

from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.models.managers.file_catalog_manager import CatalogInputError, FileCatalogManager
from app.models.managers.workspace_connection_manager import ConnectionDenied
from app.services.file_workspace.catalog_scan import catalog_scan_status
from app.services.knowledge.documents import DocumentUnavailable
from app.services.knowledge.task_entry import run_entry_operation
from app.types import ActionType
from app.web.deps import ensure_csrf, perms_can, render

router = APIRouter(prefix="/knowledge/files")
catalog = FileCatalogManager()

_SCAN_MESSAGES = {
    "partial": "Обход выбранной папки не завершён. Показаны только ранее сохранённые сведения.",
    "running": "Обрабатывается страница обхода выбранной папки. Показаны только сохранённые сведения.",
    "exhausted": "Достигнут конец запрошенных списков. Это не снимок диска: изменения во время обхода могут быть не учтены.",
    "limited": "Обход остановлен из-за ограничения страниц, числа папок или глубины. Полный список файлов не подтверждён.",
    "policy_changed": "Настройки доступа изменились; требуется начать обход заново.",
}
_ERROR_MESSAGES = {
    "reauthorization_required": "Источник запросил повторную авторизацию.",
    "rate_limited": "Источник временно ограничил частоту запросов.",
    "provider_unavailable": "Источник временно недоступен.",
    "response_too_large": "Ответ источника превысил допустимый размер.",
    "invalid_provider_response": "Ответ источника не удалось безопасно обработать.",
    "catalog_quota": "Достигнут лимит записей каталога.",
    "observation_quota": "Достигнут лимит истории метаданных.",
}


def _scan_message(status):
    if not status:
        return None
    if status["state"] == "error":
        return _ERROR_MESSAGES.get(status["error_code"], "Обход приостановлен из-за ошибки.") + (
            " Обход не завершён; сохранённые сведения могут быть неполными."
        )
    return _SCAN_MESSAGES.get(status["state"])


def _actor(request):
    if not settings.FILE_CATALOG_UI_ENABLED:
        raise HTTPException(404, "Каталог недоступен")
    user = getattr(request.state, "web_user", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if user is None or type(tenant_id) is not int or tenant_id <= 0:
        raise HTTPException(404, "Каталог недоступен")
    return {"tenant_id": tenant_id, "actor_id": user.id}


def _unavailable():
    # Same response for foreign, revoked, unsupported or missing selectors.
    return HTTPException(404, "Каталог недоступен")


def _render_catalog(request, template, **context):
    response = render(request, template, **context)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        }
    )
    return response


@router.get("")
async def file_catalog_page(
    request: Request,
    connection_id: int | None = Query(None, ge=1, le=2_147_483_647),
    q: str = Query("", max_length=200),
    after: int = Query(0, ge=0, le=2_147_483_647),
    lifecycle: str = Query("", max_length=16),
):
    args = _actor(request)
    lifecycle_filter = lifecycle.strip() or None
    try:
        mounts = await catalog.connections(**args)
        selected = next((mount for mount in mounts if mount["id"] == connection_id), None)
        if connection_id is not None and selected is None:
            raise ConnectionDenied()
        selected = selected or (mounts[0] if mounts else None)
        result = (
            await catalog.list_page(
                **args,
                connection_id=selected["id"],
                query=q,
                after=after,
                limit=50,
                lifecycle=lifecycle_filter,
            )
            if selected
            else {"items": [], "next_after": None}
        )
        status = await catalog_scan_status(**args, connection_id=selected["id"]) if selected else None
    except ConnectionDenied:
        raise _unavailable() from None
    except CatalogInputError:
        raise HTTPException(400, "Некорректный запрос каталога") from None
    except DBAPIError:
        # A missing/unavailable catalog is not an empty, synchronized folder.
        raise HTTPException(503, "Каталог временно недоступен") from None
    next_url = None
    if result["next_after"] is not None:
        params = {
            "connection_id": selected["id"],
            "q": q,
            "after": result["next_after"],
        }
        if lifecycle_filter is not None:
            params["lifecycle"] = lifecycle_filter
        next_url = "/knowledge/files?" + urlencode(params)
    service_ctx: dict = {}
    if not mounts:
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "files")
    return _render_catalog(
        request,
        "web/file_catalog.html",
        section="files",
        mounts=mounts,
        selected=selected,
        **service_ctx,
        files=result["items"],
        q=q,
        lifecycle=lifecycle_filter or "",
        next_url=next_url,
        after=after,
        scan_message=_scan_message(status),
    )


@router.get("/{object_id}")
async def file_catalog_detail(
    request: Request,
    object_id: int,
    connection_id: int = Query(..., ge=1, le=2_147_483_647),
):
    args = _actor(request)
    try:
        # Detail never trusts a posted title, path, source_ref, URL or boundary.
        item = await catalog.detail(**args, connection_id=connection_id, object_id=object_id)
    except ConnectionDenied:
        raise _unavailable() from None
    except DBAPIError:
        raise HTTPException(503, "Каталог временно недоступен") from None
    can_task_entry = (
        item["kind"] == "file"
        and item.get("lifecycle_state", "present") == "present"
        and perms_can(request, "plannertask", ActionType.CREATE)
    )
    return _render_catalog(
        request,
        "web/file_catalog_detail.html",
        file=item,
        connection_id=connection_id,
        workspace_actions=settings.FILE_WORKSPACE_ACTIONS_ENABLED
        and item["kind"] == "file"
        and item.get("lifecycle_state", "present") == "present",
        can_task_entry=can_task_entry,
        entry_result=None,
        entry_error=None,
    )


@router.post("/{object_id}/task-entry")
async def file_catalog_task_entry(
    request: Request,
    object_id: int,
    connection_id: int = Query(..., ge=1, le=2_147_483_647),
):
    """Create a metadata-only canonical task bound to one present cloud file catalog entry."""
    args = _actor(request)
    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf", ""))):
        raise HTTPException(403, "Некорректный CSRF-токен")
    try:
        item = await catalog.detail(**args, connection_id=connection_id, object_id=object_id)
    except ConnectionDenied:
        raise _unavailable() from None
    except DBAPIError:
        raise HTTPException(503, "Каталог временно недоступен") from None

    task_title = str(form.get("task_title", "")).strip() or None
    entry_result = None
    entry_error = None
    status_code = 200
    try:
        entry_result = await run_entry_operation(
            {
                "operation": "cite_metadata",
                "boundary": "cloud",
                "inputs": [
                    {
                        "kind": "file_catalog_object",
                        "resource_id": object_id,
                        "connection_id": connection_id,
                        "format": "metadata_only",
                    }
                ],
                "create_task": True,
                "task_title": task_title,
            }
        )
    except PermissionError:
        entry_error = "Недостаточно прав для создания задачи по этому файлу."
        status_code = 403
    except DocumentUnavailable:
        entry_error = "Запись файла недоступна, отсутствует на диске или устарела."
        status_code = 404
    except ValueError:
        entry_error = "Некорректные параметры задачи."
        status_code = 422

    can_task_entry = (
        item["kind"] == "file"
        and item.get("lifecycle_state", "present") == "present"
        and perms_can(request, "plannertask", ActionType.CREATE)
    )
    response = _render_catalog(
        request,
        "web/file_catalog_detail.html",
        file=item,
        connection_id=connection_id,
        workspace_actions=settings.FILE_WORKSPACE_ACTIONS_ENABLED
        and item["kind"] == "file"
        and item.get("lifecycle_state", "present") == "present",
        can_task_entry=can_task_entry,
        entry_result=entry_result,
        entry_error=entry_error,
    )
    response.status_code = status_code
    return response
