"""Versioned documents and revision approval router (P12-T03).

Provides the `/documents` route displaying versioned contracts, specifications,
content hashes, and revision approval statuses.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.services.knowledge.document_chains import document_chains_page
from app.services.knowledge.task_entry import run_entry_operation, source_availability
from app.services.knowledge.workspace import document_rows
from app.types import ActionType
from app.web.deps import ensure_csrf, perms_can, render

router = APIRouter()


def _positive_int(value: object, default: int, *, minimum: int = 1, maximum: int = 1000) -> int:
    if type(value) is int and minimum <= value <= maximum:
        return value
    return default


@router.get("/documents")
async def documents_page(
    request: Request,
    boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$"),
    page: int = Query(1, ge=1, le=1000),
    page_size: int = Query(10, ge=1, le=50),
):
    """Render versioned documents page with immutable SHA256 hashes and document chains."""
    page_num = _positive_int(page, 1, minimum=1, maximum=1000)
    size_num = _positive_int(page_size, 10, minimum=1, maximum=50)
    rows = await document_rows(boundary)
    chains = await document_chains_page(boundary=boundary, page=page_num, page_size=size_num)
    service_ctx: dict = {}
    if not rows and not chains["items"]:
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "documents")
    return render(
        request,
        "web/documents.html",
        section="documents",
        evidence_rows=rows,
        document_chains=chains,
        boundary=boundary,
        source_types=source_availability(boundary),
        can_create_task=perms_can(request, "plannertask", ActionType.CREATE),
        entry_result=None,
        entry_error=None,
        **service_ctx,
    )


@router.post("/documents/entry-run")
async def documents_entry_run(request: Request):
    """Run the P22-T92 baseline operation on selected authorized document versions."""
    from fastapi import HTTPException

    from app.services.knowledge.documents import DocumentConflict, DocumentUnavailable

    form = await request.form()
    if not ensure_csrf(request, str(form.get("_csrf", ""))):
        raise HTTPException(403, "Некорректный CSRF-токен")
    boundary = _boundary(str(form.get("boundary", "cloud")))
    operation = str(form.get("operation", "convert_to_text")).strip()
    source_format = str(form.get("source_format", "markdown")).strip()
    create_task = str(form.get("create_task", "")).strip() in {"1", "true", "on", "yes"}
    task_title = str(form.get("task_title", "")).strip() or None
    raw_items = [str(v).strip() for v in form.getlist("document_ref") if str(v).strip()]

    inputs = []
    for raw in raw_items:
        parts = raw.split(":", 1)
        if not parts[0].isascii() or not parts[0].isdecimal() or parts[0].startswith("0"):
            raise HTTPException(422, "Некорректный идентификатор документа")
        item = {"kind": "document_version", "resource_id": int(parts[0]), "format": source_format}
        if len(parts) == 2 and parts[1]:
            if not parts[1].isascii() or not parts[1].isdecimal() or parts[1].startswith("0"):
                raise HTTPException(422, "Некорректный идентификатор версии")
            item["revision_id"] = int(parts[1])
        inputs.append(item)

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
        entry_error = "Выбранная версия документа недоступна или права были отозваны."
        status_code = 404
    except DocumentConflict:
        entry_error = "Версия документа изменилась; обновите страницу."
        status_code = 409
    except ValueError:
        entry_error = (
            "Неподдерживаемая операция, формат или набор версий "
            "(преобразование принимает 1 Markdown без HTML; сравнение — 2; объединение — от 2 до 8)."
        )
        status_code = 422

    return render(
        request,
        "web/documents.html",
        status_code=status_code,
        evidence_rows=await document_rows(boundary),
        document_chains=await document_chains_page(boundary=boundary, page=1, page_size=10),
        boundary=boundary,
        source_types=source_availability(boundary),
        can_create_task=perms_can(request, "plannertask", ActionType.CREATE),
        entry_result=entry_result,
        entry_error=entry_error,
    )


# P19 business-document management uses the same service as the bearer API;
# HTML writes are separately CSRF-protected and never call the API with cookies.
async def _business_invoke(operation):
    from fastapi import HTTPException

    from app.services.knowledge.approvals import ApprovalConflict
    from app.services.knowledge.documents import DocumentConflict, DocumentUnavailable

    try:
        return await operation
    except DocumentUnavailable:
        raise HTTPException(404, "Документ недоступен") from None
    except (DocumentConflict, ApprovalConflict):
        raise HTTPException(409, "Документ изменился; обновите страницу") from None
    except PermissionError:
        raise HTTPException(403, "Недостаточно прав") from None
    except ValueError:
        raise HTTPException(422, "Некорректные данные") from None


def _boundary(value):
    from fastapi import HTTPException

    if value not in {"local_only", "company", "cloud"}:
        raise HTTPException(422, "Некорректная граница данных")
    return value


async def _business_form(request):
    from fastapi import HTTPException

    from app.web.deps import ensure_csrf

    form = await request.form()
    if not ensure_csrf(request, form.get("_csrf", "")):
        raise HTTPException(403, "Некорректный CSRF-токен")
    if len(list(form.keys())) != len(list(form.multi_items())):
        raise HTTPException(422, "Повторные поля запрещены")
    values = {key: value for key, value in form.items() if key != "_csrf"}
    boundary = _boundary(values.pop("boundary", "cloud"))
    for key in ("contact_id", "case_evidence_id", "owner_user_id", "expected_revision_id", "approver_user_id"):
        if key not in values:
            continue
        raw = values[key]
        if raw == "" and key != "expected_revision_id":
            values[key] = None
        elif isinstance(raw, str) and raw.isascii() and raw.isdecimal() and not raw.startswith("0"):
            values[key] = int(raw)
        else:
            raise HTTPException(422, "Некорректный идентификатор")
    if "tags" in values:
        values["tags"] = [value.strip() for value in values["tags"].split(",") if value.strip()]
    if values.get("change_description") == "":
        values.pop("change_description")
    return boundary, values


def _back(boundary, document_id=None):
    from fastapi.responses import RedirectResponse

    suffix = f"/{document_id}" if document_id is not None else ""
    return RedirectResponse(f"/documents/manage{suffix}?boundary={boundary}", status_code=303)


@router.get("/documents/manage")
@router.get("/documents/manage/{document_id}")
async def manage_documents(
    request: Request,
    document_id: int | None = None,
    boundary: str = Query("cloud", pattern="^(local_only|company|cloud)$"),
    before_id: int | None = Query(None, gt=0),
    history_before: int | None = Query(None, gt=0),
    from_id: int | None = Query(None, gt=0),
    to_id: int | None = Query(None, gt=0),
    granularity: str = Query("line", pattern="^(line|word)$"),
):
    from uuid import uuid4

    from app.core.permissions import get_current_user, has_permission
    from app.services.knowledge.approvals import approval_service
    from app.services.knowledge.documents import document_service
    from app.services.knowledge.versions import version_service
    from app.types import ActionType

    page = await _business_invoke(document_service.list(boundary=boundary, before_id=before_id))
    editing = await _business_invoke(document_service.get(document_id, boundary=boundary)) if document_id else None
    templates = await _business_invoke(document_service.list_templates())
    history = None
    diff = None
    if editing and boundary == "local_only":
        history = await _business_invoke(version_service.list(document_id, boundary=boundary, before_id=history_before))
        if (from_id is None) != (to_id is None):
            from fastapi import HTTPException

            raise HTTPException(422, "Выберите две версии")
        if from_id is not None:
            diff = await _business_invoke(
                version_service.diff(document_id, from_id, to_id, boundary=boundary, granularity=granularity)
            )
    actor = get_current_user()
    return render(
        request,
        "web/document_management.html",
        boundary=boundary,
        items=page["items"],
        next_before_id=page["next_before_id"],
        editing=editing,
        history=history,
        diff=diff,
        templates=templates["items"],
        can_create=has_permission(actor, "source", ActionType.CREATE),
        can_update=has_permission(actor, "source", ActionType.UPDATE),
        can_delete=has_permission(actor, "source", ActionType.DELETE),
        pending=(
            (await _business_invoke(approval_service.pending(boundary=boundary)))
            if has_permission(actor, "documentapproval", ActionType.CONFIGURE)
            else {"items": []}
        ),
        approval_key=uuid4().hex,
    )


@router.post("/documents/manage/create")
async def create_business_document(request: Request):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.document_contracts import DocumentCreate
    from app.services.knowledge.documents import document_service

    boundary, values = await _business_form(request)
    try:
        data = DocumentCreate.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректные данные документа") from None
    item = await _business_invoke(document_service.create(data))
    return _back(item.data_boundary, item.id)


@router.post("/documents/manage/{document_id}/edit")
async def edit_business_document(request: Request, document_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.document_contracts import DocumentUpdate
    from app.services.knowledge.documents import document_service

    boundary, values = await _business_form(request)
    try:
        data = DocumentUpdate.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректные данные документа") from None
    item = await _business_invoke(document_service.update(document_id, data, boundary=boundary))
    return _back(item.data_boundary, item.id)


@router.post("/documents/manage/{document_id}/transition")
async def transition_business_document(request: Request, document_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.document_contracts import DocumentTransition
    from app.services.knowledge.documents import document_service

    boundary, values = await _business_form(request)
    try:
        data = DocumentTransition.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректный переход") from None
    await _business_invoke(document_service.transition(document_id, data, boundary=boundary))
    return _back(boundary, document_id)


@router.post("/documents/manage/{document_id}/delete")
async def delete_business_document(request: Request, document_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.document_contracts import DocumentVersion
    from app.services.knowledge.documents import document_service

    boundary, values = await _business_form(request)
    if values.pop("confirm", None) != "delete":
        raise HTTPException(422, "Не подтверждено удаление всех версий")
    try:
        data = DocumentVersion.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректная версия") from None
    await _business_invoke(document_service.delete(document_id, data, boundary=boundary))
    return _back(boundary)


@router.post("/documents/manage/template")
async def create_document_template(request: Request):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.document_contracts import TemplateCreate
    from app.services.knowledge.documents import document_service

    boundary, values = await _business_form(request)
    try:
        data = TemplateCreate.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректный шаблон") from None
    await _business_invoke(document_service.create_template(data))
    return _back(boundary)


@router.post("/documents/manage/{document_id}/restore/{revision_id}")
async def restore_business_document(request: Request, document_id: int, revision_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.versions import RestoreRequest, version_service

    boundary, values = await _business_form(request)
    try:
        data = RestoreRequest.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректная версия") from None
    await _business_invoke(version_service.restore(document_id, revision_id, data, boundary=boundary))
    return _back(boundary, document_id)


@router.post("/documents/manage/{document_id}/request-approval")
async def request_document_approval(request: Request, document_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.approval_contracts import ApprovalRequest
    from app.services.knowledge.approvals import approval_service

    boundary, values = await _business_form(request)
    try:
        data = ApprovalRequest.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректный запрос согласования") from None
    await _business_invoke(approval_service.request(document_id, data, boundary=boundary))
    return _back(boundary, document_id)


@router.post("/documents/manage/{document_id}/approvals/{approval_id}/decision")
async def decide_document_approval(request: Request, document_id: int, approval_id: int):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from app.services.knowledge.approval_contracts import ApprovalDecision
    from app.services.knowledge.approvals import approval_service

    boundary, values = await _business_form(request)
    try:
        data = ApprovalDecision.model_validate(values)
    except ValidationError:
        raise HTTPException(422, "Некорректное решение") from None
    await _business_invoke(approval_service.decide(document_id, approval_id, data, boundary=boundary))
    return _back(boundary, document_id)
