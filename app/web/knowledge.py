"""Knowledge base and ACL-aware snippet retrieval router (P12-T03, P22-T92).

Provides the `/knowledge` route displaying indexed snippets from mounted
cloud drives, email attachments, and local gateways with strict ACL filtering
plus P22-T92 baseline operation and canonical task entry points.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.services.knowledge.documents import DocumentConflict, DocumentUnavailable
from app.services.knowledge.task_entry import run_entry_operation, source_availability
from app.services.knowledge.workspace import snippet_rows
from app.types import ActionType
from app.web.deps import ensure_csrf, perms_can, render

router = APIRouter()


@router.get("/knowledge")
async def knowledge_page(
    request: Request, q: str = "", boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$")
):
    """Render knowledge snippets catalog with ACL and data boundary checks."""
    snippets = await snippet_rows("knowledge", boundary, q)
    service_ctx: dict = {}
    if not snippets and not q:
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "knowledge")
    return render(
        request,
        "web/knowledge.html",
        section="knowledge",
        evidence_rows=snippets,
        q=q,
        boundary=boundary,
        source_types=source_availability(boundary),
        can_create_task=perms_can(request, "plannertask", ActionType.CREATE),
        entry_result=None,
        entry_error=None,
        **service_ctx,
    )


@router.post("/knowledge/entry-run")
async def knowledge_entry_run(request: Request):
    """Run the P22-T92 baseline operation on selected authorized knowledge snippets."""
    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf", ""))):
        raise HTTPException(403, "Некорректный CSRF-токен")
    boundary = str(form.get("boundary", "cloud")).strip()
    if boundary not in {"local_only", "company", "cloud"}:
        raise HTTPException(422, "Некорректная граница данных")
    q = str(form.get("q", "")).strip()
    operation = str(form.get("operation", "convert_to_text")).strip()
    source_format = str(form.get("source_format", "markdown")).strip()
    create_task = str(form.get("create_task", "")).strip() in {"1", "true", "on", "yes"}
    task_title = str(form.get("task_title", "")).strip() or None
    raw_ids = [str(v).strip() for v in form.getlist("snippet_id") if str(v).strip()]

    inputs = []
    for raw in raw_ids:
        if not raw.isascii() or not raw.isdecimal() or raw.startswith("0"):
            raise HTTPException(422, "Некорректный идентификатор фрагмента")
        inputs.append({"kind": "knowledge_snippet", "resource_id": int(raw), "format": source_format})

    entry_result = None
    entry_error = None
    status_code = 200
    try:
        entry_result = await run_entry_operation(
            {
                "operation": operation,
                "boundary": boundary,
                "inputs": inputs,
                "create_task": create_task,
                "task_title": task_title,
            }
        )
    except PermissionError:
        entry_error = "Недостаточно прав для выбранной операции или создания задачи."
        status_code = 403
    except DocumentUnavailable:
        entry_error = "Выбранный фрагмент базы знаний недоступен или права были отозваны."
        status_code = 404
    except DocumentConflict:
        entry_error = "Содержимое фрагмента изменилось; обновите страницу."
        status_code = 409
    except ValueError:
        entry_error = (
            "Неподдерживаемая операция, формат или набор фрагментов "
            "(преобразование принимает 1 Markdown без HTML; сравнение — 2; объединение — от 2 до 8)."
        )
        status_code = 422

    snippets = await snippet_rows("knowledge", boundary, q)
    return render(
        request,
        "web/knowledge.html",
        status_code=status_code,
        evidence_rows=snippets,
        q=q,
        boundary=boundary,
        source_types=source_availability(boundary),
        can_create_task=perms_can(request, "plannertask", ActionType.CREATE),
        entry_result=entry_result,
        entry_error=entry_error,
    )
