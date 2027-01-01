"""Web routes for provider-neutral workspace OAuth 2.0 connections (`/settings/oauth`, P13-T08)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.permissions import set_current_user
from app.core.tenant_context import tenant_scope
from app.integrations.oauth import OAuthFlowError, workspace_oauth
from app.services.calendar.contracts import CalendarError
from app.services.planner.tasks import PlannerUnavailable

from .deps import add_flash
from .gmail_settings import router as gmail_router

router = APIRouter(prefix="/settings/oauth")
# Gmail uses separate consent/custody; register literal routes before the generic flow.
router.include_router(gmail_router)
BACK = "/settings?tab=connections"


def _scope(request: Request) -> tuple[int, int]:
    user = getattr(request.state, "web_user", None)
    actor_id = getattr(user, "id", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if (
        user is None
        or not getattr(user, "is_active", False)
        or type(actor_id) is not int
        or actor_id <= 0
        or type(tenant_id) is not int
        or tenant_id <= 0
    ):
        raise OAuthFlowError("connection_denied")
    set_current_user(user)
    return tenant_id, actor_id


@router.post("/{provider_id}/start")
async def oauth_start(request: Request, provider_id: str):
    try:
        tenant_id, actor_id = _scope(request)
        if provider_id == "google_calendar":
            raise OAuthFlowError("calendar_selection_required")
        if provider_id in {"gmail", "gmail_api", "google_drive"}:
            raise OAuthFlowError("connection_denied")
        with tenant_scope(tenant_id):
            started = await workspace_oauth.start_authorization(
                tenant_id=tenant_id,
                actor_id=actor_id,
                provider_id=provider_id,
            )
    except OAuthFlowError as exc:
        return JSONResponse({"error": {"code": exc.code}}, status_code=400)
    return RedirectResponse(started["authorize_url"], status_code=302)


def _oauth_redirect(target: str, status_code: int = 302) -> RedirectResponse:
    return RedirectResponse(
        target,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/{provider_id}/callback")
async def oauth_callback(request: Request, provider_id: str, state: str = "", code: str = "", error: str = ""):
    if provider_id in {"gmail", "gmail_api", "google_drive"}:
        return _oauth_redirect(BACK)
    from_sources = False
    if provider_id == "google_calendar":
        from app.integrations.oauth.source_return import SOURCES, consume_source_return

        from_sources = bool(state and consume_source_return(request, "google_calendar", state))
        target = (
            SOURCES + "google_calendar" if from_sources else "/web/settings?tab=connections#conn-ws-google_calendar"
        )
    else:
        target = BACK
    try:
        tenant_id, actor_id = _scope(request)
        with tenant_scope(tenant_id):
            if provider_id == "google_calendar":
                from app.admin.csrf import SESSION_ID_KEY
                from app.services.calendar import google_picker
                from app.services.calendar.contracts import CallbackInput
                from app.services.calendar.service import calendar_service

                if state.startswith(google_picker.PREFIX):
                    if any(len(request.query_params.getlist(k)) > 1 for k in ("state", "code", "error")):
                        raise OAuthFlowError("invalid_state")
                    await google_picker.complete(
                        tenant_id,
                        actor_id,
                        request.session.get(SESSION_ID_KEY),
                        state=state,
                        code=code,
                        error=error,
                        from_sources=from_sources,
                    )
                    return _oauth_redirect(target, status_code=303)
                await calendar_service.callback_google(CallbackInput(state=state, code=code))
            else:
                await workspace_oauth.complete_callback(
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    provider_id=provider_id,
                    state_token=state,
                    code=code,
                )
    except (OAuthFlowError, CalendarError, PlannerUnavailable, PermissionError, ValueError) as exc:
        if provider_id == "google_calendar" and error == "access_denied" and not code:
            add_flash(request, "info", "Вход через Google отменён.")
        elif provider_id == "google_calendar":
            reason = getattr(exc, "code", "")
            message = {
                "calendar_scope_mismatch": "Подтвердите доступ к списку календарей и выбранный режим доступа к событиям.",
                "calendar_account_mismatch": "Не удалось подтвердить прежний аккаунт. Выберите тот же аккаунт Google или подключите календарь отдельно.",
                "google_calendar_unavailable": "Проверьте, включён ли Google Calendar API и есть ли у аккаунта доступ к календарю.",
                "calendar_access_denied": "У этого аккаунта нет выбранных прав на календарь.",
            }.get(reason, "Не удалось подтвердить доступ к календарю. Проверьте аккаунт Google и ID календаря.")
            add_flash(request, "error", message)
        else:
            add_flash(request, "error", "Не удалось подтвердить OAuth-авторизацию провайдера.")
        return _oauth_redirect(target, status_code=303 if from_sources else 302)
    add_flash(
        request,
        "success",
        (
            "Google Calendar успешно подключён."
            if provider_id == "google_calendar"
            else "Интеграция OAuth успешно подключена."
        ),
    )
    return _oauth_redirect(target, status_code=303 if from_sources else 302)


@router.post("/{provider_id}/{connection_id}/disconnect")
async def oauth_disconnect(request: Request, provider_id: str, connection_id: int):
    if provider_id in {"gmail", "gmail_api", "google_drive"}:
        return _oauth_redirect(BACK)
    try:
        tenant_id, actor_id = _scope(request)
        with tenant_scope(tenant_id):
            await workspace_oauth.disconnect(
                tenant_id=tenant_id,
                actor_id=actor_id,
                connection_id=connection_id,
            )
    except OAuthFlowError:
        add_flash(request, "error", "Не удалось отключить OAuth-интеграцию.")
        return RedirectResponse(BACK, status_code=302)
    add_flash(request, "success", "Интеграция OAuth отключена, секреты удалены.")
    return RedirectResponse(BACK, status_code=302)
