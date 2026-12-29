"""Workspace contact directory, using the existing authenticated shell."""

from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id
from app.models import Contact
from app.models.managers.contact_manager import ContactUnavailable, require_contact_permission
from app.services.contacts.decisions import (
    ContactDecisionUnavailable,
    decide_local_merge,
    local_merge_available,
    propose_local_merge,
    review_context,
    search_local_merge_choices,
)
from app.services.contacts.workspace import list_contacts
from app.types import ActionType
from app.web.deps import add_flash, ensure_csrf, render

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
    if page["can_update"]:
        page.update(await review_context([row["id"] for row in page.get("items", [])]))
    return render(
        request,
        "web/contacts.html",
        section="contacts",
        profile_sharing_enabled=settings.CONTACT_PROFILE_SHARING_ENABLED,
        **service_ctx,
        **page,
    )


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


def _require_review_post(request, token, workspace_id):
    if not local_merge_available() or not ensure_csrf(request, token) or workspace_id != current_tenant_id():
        raise HTTPException(403, "Contact access denied")


@router.post("/contacts/review/choices")
async def contact_review_choices(
    request: Request,
    workspace_id: int = Form(...),
    query: str = Form("", max_length=120),
    before_id: int | None = Form(None),
    token: str = Form("", alias="_csrf"),
):
    _require_review_post(request, token, workspace_id)
    try:
        async with async_session_maker() as session:
            page = await search_local_merge_choices(session, query=query, before_id=before_id)
    except ContactDecisionUnavailable:
        raise HTTPException(400, "Недоступный поиск") from None
    except PermissionError:
        raise HTTPException(403, "Contact access denied") from None
    return JSONResponse(page, headers={"Cache-Control": "no-store"})


@router.post("/contacts/review/propose")
async def propose_contact_review(
    request: Request,
    source: int = Form(...),
    target: int = Form(...),
    workspace_id: int = Form(...),
    token: str = Form("", alias="_csrf"),
):
    _require_review_post(request, token, workspace_id)
    try:
        async with async_session_maker.begin() as session:
            await propose_local_merge(session, source, target)
    except ContactDecisionUnavailable:
        raise HTTPException(409, "Это объединение сейчас недоступно") from None
    except PermissionError:
        raise HTTPException(403, "Contact access denied") from None
    return RedirectResponse("/web/contacts#contact-merge-review", status_code=303)


@router.post("/contacts/review/{decision_id}")
async def resolve_contact_review(
    request: Request,
    decision_id: int,
    decision: Literal["approve", "reject"] = Form(...),
    workspace_id: int = Form(...),
    origin: Literal["contacts", "today"] = Form("contacts"),
    token: str = Form("", alias="_csrf"),
):
    _require_review_post(request, token, workspace_id)
    try:
        async with async_session_maker.begin() as session:
            outcome = await decide_local_merge(session, decision_id, approve=decision == "approve")
    except ContactDecisionUnavailable:
        raise HTTPException(404, "Contact decision unavailable") from None
    except PermissionError:
        raise HTTPException(403, "Contact access denied") from None
    # Report the persisted result, not this tab's requested decision.
    label = {
        "approved": "Объединение подтверждено",
        "rejected": "Объединение отклонено",
        "stale": "Предложение устарело. Создайте его заново",
    }[outcome]
    add_flash(request, "success" if outcome == "approved" else "info", f"Предложение №{decision_id}: {label}.")
    return RedirectResponse("/web/" if origin == "today" else "/web/contacts", status_code=303)
