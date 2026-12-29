"""Authenticated manual contact form; it never accepts provider identity references."""

from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.core.tenant_context import TenantContextError, current_tenant_id
from app.services.contacts.manual_create import (
    ManualContactConflict,
    ManualContactInvalid,
    ManualContactUnavailable,
    create_manual_contact,
)
from app.web.deps import add_flash, ensure_csrf, perms_can, render

router = APIRouter()
_FIELDS = frozenset({"_csrf", "workspace_id", "name", "email", "phone"})
_MAX_FORM_BYTES = 8192


def _prepare(request: Request) -> tuple[int, bool]:
    workspace = current_tenant_id()
    if workspace is None or not (perms_can(request, "contact", "view") and perms_can(request, "contact", "create")):
        raise HTTPException(403, "Contact creation unavailable")
    return workspace, perms_can(request, "contact", "update")


def _form_page(request, workspace, can_add_details, *, status=200, error=""):
    return render(
        request,
        "web/contact_create.html",
        section="contacts",
        status_code=status,
        selected_workspace=workspace,
        can_add_details=can_add_details,
        form_error=error,
    )


async def _bounded_form(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Unsupported contact form")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_FORM_BYTES:
            raise HTTPException(413, "Contact form too large")
        data.extend(chunk)
    try:
        fields = parse_qsl(data.decode("utf-8"), keep_blank_values=True, max_num_fields=len(_FIELDS), errors="strict")
    except (UnicodeError, ValueError):
        raise HTTPException(422, "Invalid contact form") from None
    form = dict(fields)
    if len(form) != len(fields) or set(form).difference(_FIELDS):
        raise HTTPException(422, "Invalid contact form")
    return form


@router.get("/contacts/new")
async def contact_create_page(request: Request):
    workspace, can_add_details = _prepare(request)
    return _form_page(request, workspace, can_add_details)


@router.post("/contacts/new")
async def contact_create_submit(request: Request):
    workspace, can_add_details = _prepare(request)
    form = await _bounded_form(request)
    if not ensure_csrf(request, form.get("_csrf")):
        raise HTTPException(403, "Invalid CSRF token")
    if form.get("workspace_id") != str(workspace):
        return _form_page(
            request,
            workspace,
            can_add_details,
            status=409,
            error="Рабочее пространство изменилось. Проверьте, куда сохраняете контакт.",
        )
    email, phone = form.get("email", ""), form.get("phone", "")
    if (email.strip() or phone.strip()) and not can_add_details:
        raise HTTPException(403, "Contact details unavailable")
    try:
        await create_manual_contact(workspace_id=workspace, name=form.get("name", ""), email=email, phone=phone)
    except (PermissionError, TenantContextError):
        raise HTTPException(403, "Contact creation unavailable") from None
    except ManualContactInvalid:
        return _form_page(
            request, workspace, can_add_details, status=422, error="Проверьте имя, email и номер телефона."
        )
    except ManualContactConflict:
        return _form_page(
            request,
            workspace,
            can_add_details,
            status=409,
            error="Такие контактные данные уже сохранены. Новый контакт не создан.",
        )
    except ManualContactUnavailable:
        return _form_page(
            request, workspace, can_add_details, status=503, error="Не удалось сохранить контакт. Повторите позже."
        )
    add_flash(request, "success", "Контакт создан.")
    return RedirectResponse("/web/contacts", status_code=303, headers={"Cache-Control": "private, no-store"})
