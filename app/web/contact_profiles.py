"""Explicit sharing and review of one locally admitted profile."""

from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from app.core.config import settings
from app.core.database import async_session_maker
from app.services.contacts.shared_profiles import (
    ShareUnavailable,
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
):
    if not settings.CONTACT_PROFILE_SHARING_ENABLED:
        raise HTTPException(404, "Профили недоступны")
    try:
        page = await list_contacts()
        async with async_session_maker() as session:
            visible_profiles = await projected_shared_profiles(session, contact_id) if contact_id else []
            can_manage = True
            try:
                grants = await my_grants(session)
            except PermissionError:
                grants, can_manage = [], False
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
        items=page["items"],
        grants=grants,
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
    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid CSRF token")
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


@router.post("/contacts/profiles/{grant_id}")
async def change_grant(
    request: Request,
    grant_id: str,
    workspace_id: int = Form(...),
    operation: Literal["share", "revoke"] = Form(...),
    token: str = Form("", alias="_csrf"),
):
    if not ensure_csrf(request, token):
        raise HTTPException(403, "Invalid CSRF token")
    try:
        async with async_session_maker.begin() as session:
            function = confirm_shared_profile if operation == "share" else revoke_shared_profile
            await function(session, workspace_id=workspace_id, grant_id=grant_id)
    except PermissionError:
        raise HTTPException(403, "Доступ недоступен") from None
    except ShareUnavailable:
        raise HTTPException(409, "Профиль или подтверждение устарели") from None
    return RedirectResponse("/web/contacts/profiles", status_code=303)
