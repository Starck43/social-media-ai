"""Explicit, session-bound commands for the confirmed Disk text-file service."""

import re
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import SQLAlchemyError

from app.admin.csrf import issue_token, verify_request_token
from app.integrations.file_workspace.yandex_disk import MetadataError
from app.services.file_workspace.disk_create import disk_create_enabled, disk_create_folders
from app.services.file_workspace.queued_actions import DiskCreateRequest, disk_create
from app.services.planner.tasks import PlannerUnavailable
from app.web.deps import render

_MAX_ID = 2**31 - 1
router = APIRouter(prefix="/tasks/{task_id}/runs/{run_id}/disk-create", default_response_class=HTMLResponse)


def _page(request, task_id, run_id, *, status="edit", draft=None, preview=None, folders=(), error="", code=200):
    response = render(
        request,
        "web/task_disk_create.html",
        status_code=code,
        section="tasks",
        csrf=issue_token(request),
        task_id=task_id,
        run_id=run_id,
        status=status,
        draft=draft,
        preview=preview,
        folders=folders,
        error=error,
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _enabled():
    if not disk_create_enabled():
        raise HTTPException(404, "Создание файлов недоступно")


async def _form(request, task_id, run_id, *, confirm=False):
    _enabled()
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Нужна форма")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 65536:
            raise HTTPException(413, "Слишком большой файл")
        body.extend(chunk)
    try:
        items = parse_qsl(
            body.decode("ascii"), keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=6
        )
    except ValueError:
        raise HTTPException(400, "Некорректная форма") from None
    data = dict(items)
    if len(items) != len(data) or not verify_request_token(request, data.get("_csrf")):
        raise HTTPException(403, "Обновите страницу и проверьте форму")
    fields = {"_csrf", "connection_id", "name", "text"}
    if confirm:
        fields |= {"confirmation", "approved"}
        if data.get("approved") != "yes" or not data.get("confirmation"):
            raise HTTPException(403, "Нужно явное подтверждение")
    if (
        set(data) != fields
        or not re.fullmatch(r"[1-9][0-9]{0,9}", data["connection_id"])
        or int(data["connection_id"]) > _MAX_ID
    ):
        raise HTTPException(400, "Проверьте папку и поля формы")
    # HTML form encoders submit CRLF. Bind the same UTF-8/LF bytes on all three commands.
    text = data["text"].replace("\r\n", "\n").replace("\r", "\n")
    return DiskCreateRequest(task_id, run_id, int(data["connection_id"]), data["name"], text), data.get("confirmation")


@router.get("")
async def edit_disk_file(request: Request, task_id: int = Path(gt=0, le=_MAX_ID), run_id: int = Path(gt=0, le=_MAX_ID)):
    _enabled()
    try:
        folders = await disk_create_folders(task_id, run_id)
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(404, "Запуск недоступен") from None
    return _page(request, task_id, run_id, folders=folders)


@router.post("/preview")
async def preview_disk_file(
    request: Request, task_id: int = Path(gt=0, le=_MAX_ID), run_id: int = Path(gt=0, le=_MAX_ID)
):
    draft, _ = await _form(request, task_id, run_id)
    try:
        preview = await disk_create.preview(draft)
    except (PermissionError, PlannerUnavailable):
        raise HTTPException(403, "Проверьте доступ к запуску и папке") from None
    except ValueError:
        return _page(
            request,
            task_id,
            run_id,
            status="error",
            code=400,
            error="Проверьте имя файла .txt и объём текста. Допустимо до 8192 байт.",
        )
    except (MetadataError, TimeoutError):
        return _page(
            request, task_id, run_id, status="error", code=503, error="Не удалось проверить папку. Файл не отправлен."
        )
    return _page(request, task_id, run_id, status="preview", draft=draft, preview=preview)


@router.post("/confirm")
async def confirm_disk_file(
    request: Request, task_id: int = Path(gt=0, le=_MAX_ID), run_id: int = Path(gt=0, le=_MAX_ID)
):
    draft, confirmation = await _form(request, task_id, run_id, confirm=True)
    try:
        status = await disk_create.confirm(draft, confirmation=confirmation, approved=True)
    except (PermissionError, PlannerUnavailable, ValueError) as exc:
        if str(exc) == "disk_create_already_claimed":
            return _page(request, task_id, run_id, status="unknown", draft=draft, code=409)
        return _page(
            request,
            task_id,
            run_id,
            status="error",
            code=403,
            error="Подтверждение недействительно. Проверьте доступ, версию задачи, папку и текст.",
        )
    except (MetadataError, TimeoutError, SQLAlchemyError):
        status = "unknown"
    return _page(request, task_id, run_id, status=status, draft=draft)


@router.post("/reconcile")
async def reconcile_disk_file(
    request: Request, task_id: int = Path(gt=0, le=_MAX_ID), run_id: int = Path(gt=0, le=_MAX_ID)
):
    draft, _ = await _form(request, task_id, run_id)
    try:
        status = await disk_create.reconcile(draft)
    except (PermissionError, PlannerUnavailable, ValueError):
        return _page(
            request,
            task_id,
            run_id,
            status="error",
            code=403,
            error="Не удалось сверить запись. Проверьте доступ, исходную папку, имя и текст файла.",
        )
    except (MetadataError, TimeoutError, SQLAlchemyError):
        status = "unknown"
    return _page(request, task_id, run_id, status=status, draft=draft)
