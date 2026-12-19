"""Workspace contact directory, using the existing authenticated shell."""

from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from app.models import Contact
from app.models.managers.contact_manager import ContactUnavailable, require_contact_permission
from app.services.contacts.workspace import list_contacts
from app.types import ActionType
from app.web.deps import ensure_csrf, render

router = APIRouter()


@router.get("/contacts")
async def contacts_page(request: Request, before_id: int | None = Query(None, gt=0)):
    try:
        page = await list_contacts(limit=50, before_id=before_id)
    except PermissionError:
        raise HTTPException(403, "Contact access denied") from None
    try:
        require_contact_permission(ActionType.UPDATE)
        page["can_update"] = True
    except PermissionError:
        page["can_update"] = False
    service_ctx: dict = {}
    if not page.get("items"):
        from app.web.section_services import section_service_context

        service_ctx = await section_service_context(request, "contacts")
    return render(request, "web/contacts.html", section="contacts", **service_ctx, **page)


@router.post("/contacts/{contact_id}/standing")
async def set_standing(
    request: Request,
    contact_id: int,
    standing: Literal["normal", "low", "important"] = Form(...),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid CSRF token")
    try:
        await Contact.objects.update_by_id(contact_id, standing=standing)
    except ContactUnavailable:
        raise HTTPException(404, "Contact unavailable") from None
    except PermissionError:
        raise HTTPException(403, "Contact access denied") from None
    return RedirectResponse("/web/contacts", status_code=303)
