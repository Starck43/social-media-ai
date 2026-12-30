"""Explicit sharing and review of one locally admitted profile."""

from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.config import settings
from app.core.database import async_session_maker
from app.core.tenant_context import current_tenant_id
from app.services.contacts.shared_profiles import (
    ShareUnavailable,
    adoption_grant_choices,
    confirm_shared_profile,
    grant_shared_profile,
    my_grants,
    preview_shared_profile,
    profile_choices,
    projected_shared_profiles,
    revoke_shared_profile,
)
from app.services.contacts.workspace import list_contacts
from app.web.deps import ensure_csrf, render

router = APIRouter()


@router.get("/contacts/profiles")
async def contact_profiles(
    request: Request,
    contact_id: int | None = Query(None, gt=0),
    message_id: int | None = Query(None, gt=0),
    before_id: int | None = Query(None, gt=0),
):
    if not settings.CONTACT_PROFILE_SHARING_ENABLED:
        raise HTTPException(404, "Профили недоступны")
    try:
        page = await list_contacts()
        async with async_session_maker() as session:
            visible_profiles = await projected_shared_profiles(session, contact_id) if contact_id else []
            can_manage = True
            try:
                grants_page = await my_grants(session, before_id=before_id)
            except PermissionError:
                grants_page, can_manage = {"items": [], "next_before_id": None, "workspace_id": None}, False
            choices = await profile_choices(session, contact_id) if contact_id and can_manage else []
            preview = (
                await preview_shared_profile(session, message_id=message_id, contact_id=contact_id)
                if contact_id and message_id and can_manage
                else None
            )
    except PermissionError:
        raise HTTPException(403, "Доступ недоступен") from None
    except ShareUnavailable:
        raise HTTPException(409, "Профиль недоступен") from None
    return render(
        request,
        "web/contact_profiles.html",
        section="contacts",
        items=page["items"],
        grants=grants_page["items"],
        next_grant_before_id=grants_page["next_before_id"],
        grant_before_id=before_id,
        profile_workspace_id=grants_page["workspace_id"],
        contact_id=contact_id,
        message_id=message_id,
        choices=choices,
        visible_profiles=visible_profiles,
        can_manage=can_manage,
        preview=preview,
    )


@router.post("/contacts/profiles/grant")
async def create_grant(
    request: Request,
    workspace_id: int = Form(...),
    contact_id: int = Form(...),
    message_id: int = Form(...),
    snapshot: str = Form(...),
    audience: Literal["workspace_contacts"] = Form(...),
    operation: Literal["share", "defer"] = Form(...),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token) or workspace_id != current_tenant_id():
        raise HTTPException(403, "Доступ недоступен")
    try:
        async with async_session_maker.begin() as session:
            ref = await grant_shared_profile(
                session,
                workspace_id=workspace_id,
                contact_id=contact_id,
                message_id=message_id,
                preview_snapshot=snapshot,
            )
            if operation == "share":
                await confirm_shared_profile(session, workspace_id=workspace_id, grant_id=ref)
    except PermissionError:
        raise HTTPException(403, "Доступ недоступен") from None
    except ShareUnavailable:
        raise HTTPException(409, "Профиль или подтверждение устарели") from None
    return RedirectResponse("/web/contacts/profiles", status_code=303)


@router.post("/contacts/profiles/adoption-choices")
async def adoption_choices(
    request: Request,
    workspace_id: int = Form(...),
    before_id: int | None = Form(None, gt=0),
    connection_ids: list[int] = Form(default=[]),
    token: str = Form("", alias="_csrf"),
):
    if (
        not settings.CONTACT_PROFILE_SHARING_ENABLED
        or not ensure_csrf(request, token)
        or workspace_id != current_tenant_id()
    ):
        raise HTTPException(403, "Доступ недоступен")
    try:
        async with async_session_maker() as session:
            result = await adoption_grant_choices(session, before_id=before_id, connection_ids=connection_ids)
    except PermissionError:
        raise HTTPException(403, "Доступ недоступен") from None
    except ShareUnavailable:
        raise HTTPException(400, "Профили недоступны") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/contacts/profiles/{grant_id}")
async def change_grant(
    request: Request,
    grant_id: str,
    workspace_id: int = Form(...),
    operation: Literal["share", "revoke"] = Form(...),
    grant_before_id: int | None = Form(None, gt=0, le=2147483647),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token) or workspace_id != current_tenant_id():
        raise HTTPException(403, "Доступ недоступен")
    try:
        async with async_session_maker.begin() as session:
            function = confirm_shared_profile if operation == "share" else revoke_shared_profile
            await function(session, workspace_id=workspace_id, grant_id=grant_id)
    except PermissionError:
        raise HTTPException(403, "Доступ недоступен") from None
    except ShareUnavailable:
        raise HTTPException(409, "Профиль или подтверждение устарели") from None
    location = "/web/contacts/profiles" + (f"?before_id={grant_before_id}" if grant_before_id else "")
    return RedirectResponse(location, status_code=303)
